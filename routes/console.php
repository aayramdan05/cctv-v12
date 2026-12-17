<?php

use Illuminate\Support\Facades\Schedule;

// --- SCHEDULER MONITORING CCTV ---

// Mengecek status koneksi (Online/Offline) seluruh kamera CCTV setiap 1 menit
Schedule::command('cctv:check-status')->everyMinute();

// Membersihkan camera_events & cctv_ai_events lama sesuai retention_days masing-masing node
Schedule::command('cctv:prune-events')->dailyAt('02:00')->withoutOverlapping();
