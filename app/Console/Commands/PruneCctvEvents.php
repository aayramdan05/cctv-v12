<?php

namespace App\Console\Commands;

use App\Models\Cctv;
use App\Models\Server;
use Illuminate\Console\Command;
use Illuminate\Support\Carbon;
use Illuminate\Support\Facades\DB;

class PruneCctvEvents extends Command
{
    protected $signature = 'cctv:prune-events {--default-days=7 : Retensi default jika server tidak memiliki nilai retention_days}';
    protected $description = 'Hapus data lama camera_events dan cctv_ai_events sesuai retention_days masing-masing node server';

    public function handle(): int
    {
        $defaultDays = max(1, (int) $this->option('default-days'));
        $totalCameraEvents = 0;
        $totalAiEvents = 0;

        $servers = Server::all();
        foreach ($servers as $server) {
            $retentionDays = max(1, (int) ($server->retention_days ?: $defaultDays));
            $cutoff = now()->subDays($retentionDays)->startOfDay();
            $cctvIds = Cctv::where('server_id', $server->id)->pluck('id')->all();

            if (empty($cctvIds)) {
                continue;
            }

            $deletedCamera = $this->pruneTable('camera_events', $cctvIds, $cutoff);
            $deletedAi = $this->pruneTable('cctv_ai_events', $cctvIds, $cutoff);

            $totalCameraEvents += $deletedCamera;
            $totalAiEvents += $deletedAi;

            $this->line("Node {$server->id} ({$server->ip_address}, retensi {$retentionDays} hari): {$deletedCamera} camera_events, {$deletedAi} cctv_ai_events dihapus.");
        }

        // Kamera Master / tanpa node server menggunakan retensi default
        $masterCctvIds = Cctv::whereNull('server_id')->pluck('id')->all();
        if (!empty($masterCctvIds)) {
            $cutoff = now()->subDays($defaultDays)->startOfDay();
            $deletedCamera = $this->pruneTable('camera_events', $masterCctvIds, $cutoff);
            $deletedAi = $this->pruneTable('cctv_ai_events', $masterCctvIds, $cutoff);

            $totalCameraEvents += $deletedCamera;
            $totalAiEvents += $deletedAi;

            $this->line("Master (retensi {$defaultDays} hari): {$deletedCamera} camera_events, {$deletedAi} cctv_ai_events dihapus.");
        }

        $this->info("Selesai! Total dihapus: {$totalCameraEvents} camera_events, {$totalAiEvents} cctv_ai_events.");

        return self::SUCCESS;
    }

    /**
     * Delete old rows in small batches so PostgreSQL locks stay brief.
     */
    private function pruneTable(string $table, array $cctvIds, Carbon $cutoff): int
    {
        $totalDeleted = 0;
        $batchSize = 5000;

        do {
            $ids = DB::table($table)
                ->whereIn('cctv_id', $cctvIds)
                ->where('event_time', '<', $cutoff)
                ->limit($batchSize)
                ->pluck('id')
                ->all();

            if (empty($ids)) {
                break;
            }

            $deleted = DB::table($table)->whereIn('id', $ids)->delete();
            $totalDeleted += $deleted;

            // Beri jeda singkat agar tidak membebani I/O atau lock query produksi
            usleep(50000);
        } while (count($ids) === $batchSize);

        return $totalDeleted;
    }
}
