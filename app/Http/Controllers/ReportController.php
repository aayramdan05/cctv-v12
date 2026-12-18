<?php

namespace App\Http\Controllers;

use Illuminate\Http\Request;
use Illuminate\Support\Facades\Cache;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Gate;
use App\Models\Cctv;
use App\Models\Building;
use App\Models\Server;
use Barryvdh\DomPDF\Facade\Pdf;

class ReportController extends Controller
{
    /**
     * Build the base filtered CCTV query without expensive per-row subqueries.
     */
    private function buildFilteredQuery(Request $request)
    {
        $query = Cctv::with(['building', 'server'])->orderBy('id');

        if ($request->filled('search')) {
            $searchTerms = array_filter(explode(' ', strtolower($request->input('search'))));
            foreach ($searchTerms as $term) {
                $cleanId = ltrim($term, '#');
                $query->where(function ($q) use ($term, $cleanId) {
                    $q->where(DB::raw('LOWER(nama_cctv)'), 'like', "%{$term}%")
                      ->orWhere(DB::raw('LOWER(kode_cctv)'), 'like', "%{$term}%")
                      ->orWhere('ip', 'like', "%{$term}%");
                    if (ctype_digit($cleanId)) {
                        $q->orWhere('id', (int) $cleanId);
                    }
                });
            }
        }

        if ($request->filled('building_id')) {
            $query->where('building_id', $request->input('building_id'));
        }

        if ($request->filled('server_id')) {
            $query->where('server_id', $request->input('server_id'));
        }

        if ($request->filled('penempatan')) {
            $query->where('penempatan', $request->input('penempatan'));
        }

        if ($request->filled('status')) {
            $query->where('status', $request->input('status'));
        }

        return $query;
    }

    /**
     * Cache average recording size per CCTV for 1 hour to avoid scanning recordings on every request.
     */
    private function getAvgRecordingSizes(): array
    {
        return Cache::remember('cctv_avg_recording_size_map', 3600, function () {
            return DB::table('recordings')
                ->select('cctv_id', DB::raw('AVG(size_mb) as avg_size'))
                ->groupBy('cctv_id')
                ->pluck('avg_size', 'cctv_id')
                ->toArray();
        });
    }

    /**
     * Attach cached average recording sizes onto a collection of CCTVs.
     */
    private function attachAvgSizes(iterable $cctvs): void
    {
        $avgSizes = $this->getAvgRecordingSizes();
        foreach ($cctvs as $cctv) {
            $cctv->recordings_avg_size_mb = $avgSizes[$cctv->id] ?? 0;
        }
    }

    /**
     * Display the CCTV report view with filters.
     */
    public function index(Request $request)
    {
        Gate::authorize('report_view');

        $cctvs = $this->buildFilteredQuery($request)->paginate(25)->withQueryString();
        $this->attachAvgSizes($cctvs->getCollection());

        $buildings = Cache::remember('report_buildings_list', 300, fn () => Building::orderBy('nama_gedung')->get());
        $servers = Cache::remember('report_servers_list', 300, fn () => Server::orderBy('id')->get());

        $topStorageCctvs = Cache::remember('top_10_storage_cctvs', 3600, function () {
            $avgSizes = $this->getAvgRecordingSizes();
            arsort($avgSizes);
            $topIds = array_slice($avgSizes, 0, 10, true);

            if (empty($topIds)) {
                return collect();
            }

            $topCctvs = Cctv::whereIn('id', array_keys($topIds))->get()->keyBy('id');
            $result = collect();
            foreach ($topIds as $cctvId => $avgSize) {
                if ($cctv = $topCctvs->get($cctvId)) {
                    $cctv->recordings_avg_size_mb = $avgSize;
                    $result->push($cctv);
                }
            }
            return $result;
        });

        return view('reports.index', compact('cctvs', 'buildings', 'servers', 'topStorageCctvs'));
    }

    /**
     * Export the filtered CCTV dataset to CSV using streaming to avoid timeouts and high memory usage.
     */
    public function exportCsv(Request $request)
    {
        Gate::authorize('report_view');

        $avgSizes = $this->getAvgRecordingSizes();
        $query = $this->buildFilteredQuery($request);
        $filename = 'Report_CCTV_' . date('Ymd_His') . '.csv';

        return response()->streamDownload(function () use ($query, $avgSizes) {
            $handle = fopen('php://output', 'w');
            // UTF-8 BOM agar karakter terbaca rapi di Microsoft Excel
            fwrite($handle, "\xEF\xBB\xBF");

            fputcsv($handle, [
                'No.',
                'Kode CCTV',
                'Nama CCTV',
                'Merk CCTV',
                'IP Address',
                'Ukuran File / 15 Menit',
                'Penempatan',
                'Gedung',
                'Kode Gedung',
                'Fakultas',
                'Server Node',
                'IP Server',
                'Latitude',
                'Longitude',
                'Status',
            ]);

            $no = 1;
            $query->chunk(500, function ($cctvs) use ($handle, $avgSizes, &$no) {
                foreach ($cctvs as $cctv) {
                    $avgSize = $avgSizes[$cctv->id] ?? 0;
                    fputcsv($handle, [
                        $no++,
                        $cctv->kode_cctv,
                        $cctv->nama_cctv,
                        $cctv->merk,
                        $cctv->ip ?? '-',
                        $avgSize ? round($avgSize, 2) . ' MB' : '0 MB',
                        $cctv->penempatan,
                        $cctv->building ? $cctv->building->nama_gedung : '-',
                        $cctv->building ? $cctv->building->kode_gedung : '-',
                        $cctv->building ? $cctv->building->fakultas : '-',
                        $cctv->server ? $cctv->server->name : '-',
                        $cctv->server ? $cctv->server->ip_address : '-',
                        $cctv->lat ?? '-',
                        $cctv->lng ?? '-',
                        strtoupper($cctv->status),
                    ]);
                }
            });

            fclose($handle);
        }, $filename, [
            'Content-Type' => 'text/csv; charset=UTF-8',
        ]);
    }

    /**
     * Export the filtered CCTV dataset to PDF.
     */
    public function exportPdf(Request $request)
    {
        Gate::authorize('report_view');

        ini_set('max_execution_time', 300);
        ini_set('memory_limit', '512M');

        $cctvs = $this->buildFilteredQuery($request)->get();
        $this->attachAvgSizes($cctvs);

        $pdf = Pdf::loadView('reports.pdf', compact('cctvs'))
                  ->setPaper('a4', 'landscape')
                  ->setOption([
                      'isRemoteEnabled' => false,
                      'isPhpEnabled' => false,
                      'isJavascriptEnabled' => false,
                      'dpi' => 72,
                  ]);

        return $pdf->download('Report_CCTV_' . date('Ymd_His') . '.pdf');
    }
}
