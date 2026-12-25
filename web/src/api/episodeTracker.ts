import { get, post } from './request';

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
}

export const episodeTrackerApi = {
  preview: (restart = false) => post<EpisodePreview>(
    restart ? 'episode-tracker/preview?restart=true' : 'episode-tracker/preview', {}, 180_000),
  scan: () => post<{ queued: boolean }>('episode-tracker/scan'),
  status: () => get<{ status: string; result: EpisodeReport | null }>('episode-tracker/status'),
};
