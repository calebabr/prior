import { useMemo } from 'react';
import { useResource } from './useResource.js';
import { api } from '../services/api.js';
import { normalizeCatalog } from '../utils/catalog.js';

/**
 * The strategy catalog (GET /api/catalog), read-only: ideas and where each stands, plus the strategies that trade.
 *   const { entries, trading, stages, loading, error, unavailable, reload } = useCatalog();
 * `entries` / `trading` are always arrays (empty until loaded or when the load failed), so callers never need a
 * guard. A failed load never throws: `error` carries it. `unavailable` is true when the server has no catalog route
 * (an older API, HTTP 404): callers show nothing for it rather than an error.
 */
export default function useCatalog() {
  const { data, error, loading, reload } = useResource(() => api.getCatalog(), '/api/catalog');
  const catalog = useMemo(() => normalizeCatalog(data), [data]);
  const unavailable = !!error && error.status === 404;
  return { ...catalog, loaded: data != null, loading, error: unavailable ? null : error, unavailable, reload };
}
