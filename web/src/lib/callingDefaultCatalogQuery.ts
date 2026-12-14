import { useQuery, type QueryClient } from "@tanstack/react-query";
import {
  listCallingDefaultCatalogs,
  syncCallingDefaults,
  type CallingDefaultsCatalogRow,
  type CallingDefaultsSyncOptions,
} from "./callingDefaultsApi";
import { getOmnigentServerIdentity } from "./host";

export function callingDefaultCatalogQueryKey(server = getOmnigentServerIdentity()) {
  return ["calling-default-catalogs", server] as const;
}

/** All host surfaces subscribe to the same stored rows. */
export function useCallingDefaultCatalogs<T = CallingDefaultsCatalogRow[]>(
  enabled = true,
  select?: (data: CallingDefaultsCatalogRow[]) => T,
  poll = true,
) {
  return useQuery({
    queryKey: callingDefaultCatalogQueryKey(),
    queryFn: listCallingDefaultCatalogs,
    enabled,
    select,
    staleTime: 60_000,
    refetchInterval: enabled && poll ? 60_000 : false,
  });
}

export async function refreshCallingDefaultCatalogs(
  client: QueryClient,
  options?: CallingDefaultsSyncOptions,
) {
  const queryKey = callingDefaultCatalogQueryKey();
  const rows = await syncCallingDefaults(options);
  await client.cancelQueries({ queryKey, exact: true });
  await client.invalidateQueries({ queryKey, exact: true });
  return rows;
}
