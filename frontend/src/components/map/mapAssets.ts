import { areasFrom, type Area, type GeoJSON, type Pair } from './terrain';

export interface MapAssets {
  areas: Area[];
  streets: Pair[][];
}

let cachedAssets: Promise<MapAssets> | null = null;

async function fetchJson<T>(url: string): Promise<T> {
  const response = await fetch(url);
  if (!response.ok) {
    throw new Error(`HTTP ${response.status} for ${url}`);
  }
  return (await response.json()) as T;
}

export function loadMapAssets(): Promise<MapAssets> {
  if (!cachedAssets) {
    cachedAssets = (async () => {
      const [geo, streets] = await Promise.all([
        fetchJson<GeoJSON>('/assets/shanghai.json'),
        fetchJson<Pair[][]>('/assets/street-lines.json').catch(() => [] as Pair[][]),
      ]);
      return {
        areas: areasFrom(geo),
        streets: Array.isArray(streets) ? streets : [],
      };
    })().catch((err) => {
      cachedAssets = null;
      throw err;
    });
  }
  return cachedAssets;
}

export function clearMapAssetsCache(): void {
  cachedAssets = null;
}
