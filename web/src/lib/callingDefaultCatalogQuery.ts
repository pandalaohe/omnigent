import { getOmnigentServerIdentity } from "./host";

export function callingDefaultCatalogQueryKey(server = getOmnigentServerIdentity()) {
  return ["calling-default-catalogs", server] as const;
}
