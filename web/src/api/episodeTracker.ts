import { apiUrl, get, post } from './request';

export interface EpisodeReport {
  date: string;
  total: number;
  missing: number;
  found: number;
  errors: string[];
  shows: Array<{
    id: number;
    title: string;
    seasons: Array<{ season: number; latest: number; missing: string }>;
  }>;
}

export interface EpisodePreview extends EpisodeReport {
  start: number;
  end: number;
  next: number;
  export: EpisodeExport | null;
}

export interface EpisodeExport {
  date: string;
  checked: number;
  total: number;
  missing: number;
}

export interface EpisodePreviewTask {
  id: string;
  status: 'running' | 'succeeded' | 'failed';
  error: string | null;
}

export interface EpisodeTrackerStatus {
  status: string;
  result: EpisodeReport | null;
  preview_export: EpisodeExport | null;
  preview: (EpisodePreviewTask & { result: EpisodePreview | null; result_id: string | null }) | null;
}

export const episodeTrackerApi = {
  preview: (restart: boolean, after: string | null) => {
    const params = new URLSearchParams({ after: after ?? '' });
    if (restart) params.set('restart', 'true');
    return post<EpisodePreviewTask>(`episode-tracker/preview?${params}`);
  },
  exportUrl: apiUrl('episode-tracker/preview/export'),
  scan: () => post<{ queued: boolean }>('episode-tracker/scan'),
  status: () => get<EpisodeTrackerStatus>('episode-tracker/status'),
};
