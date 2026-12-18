<?php

namespace App\Http\Controllers;

use App\Models\Cctv;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\Log;

class MapController extends Controller
{
    /**
     * Show the main map view.
     */
    public function index()
    {
        return view('map.index');
    }

    /**
     * Get Outdoor CCTV data from local database.
     */
    public function getCctvData()
    {
        try {
            // Hanya ambil kamera Outdoor yang punya koordinat dan sesuai hak akses user
            $cctvs = Cctv::accessibleByAuth()
                        ->where('penempatan', 'Outdoor')
                        ->whereNotNull('lat')
                        ->whereNotNull('lng')
                        ->get()
                        ->map(function($cctv) {
                            return [
                                'id' => $cctv->id,
                                'name' => $cctv->nama_cctv,
                                'building' => $cctv->building ? $cctv->building->nama_gedung : 'Area Kampus',
                                'lat' => (float) $cctv->lat,
                                'lng' => (float) $cctv->lng,
                                'status' => $cctv->status,
                                'stream_url' => $cctv->live_stream_url
                            ];
                        });

            return response()->json($cctvs);
        } catch (\Exception $e) {
            Log::error('Map CCTV Data Error: ' . $e->getMessage());
            return response()->json(['error' => 'Gagal mengambil data kamera.'], 500);
        }
    }

    /**
     * Update coordinates only (Admin Quick Edit)
     */
    public function updateCoordinates(Request $request)
    {
        if (\Illuminate\Support\Facades\Gate::denies('map_update_coords')) {
            return response()->json(['error' => 'Unauthorized'], 403);
        }

        $request->validate([
            'id' => 'required|exists:cctvs,id',
            'lat' => 'required|numeric',
            'lng' => 'required|numeric',
        ]);

        $cctv = Cctv::findOrFail($request->id);
        $cctv->update([
            'lat' => $request->lat,
            'lng' => $request->lng
        ]);

        return response()->json(['message' => 'Koordinat berhasil diperbarui']);
    }
}
