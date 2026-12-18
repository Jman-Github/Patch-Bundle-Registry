import {CatalogError} from "../../shared/catalog.js";

// R2 can fail on the initial lookup or while consuming the returned body.
// Missing objects and malformed stored JSON are catalog integrity problems.
class ArchiveFailure extends Error {}
export async function readArchive(target, method, ...args) {
  try { return await target[method](...args); }
  catch (cause) {
    if (method === "json" && cause instanceof SyntaxError)
      throw new CatalogError("Catalog snapshot unreadable",503);
    throw new ArchiveFailure("Possible temporary archive failure",{cause});
  }
}

export class RefreshFailure extends CatalogError {
  constructor() { super("Refresh status temporarily unavailable",503); }
}

export function failureCode(error) {
  if (error instanceof ArchiveFailure) return "R2_UNAVAILABLE";
  if (error instanceof RefreshFailure) return "UPSTREAM_UNAVAILABLE";
  if (!(error instanceof CatalogError)) return "INTERNAL_ERROR";
  if (error.message === "Catalog generation mismatch") return "GENERATION_MISMATCH";
  if (/^(?:Too many )?Reseam (?:native )?release /.test(error.message))
    return "UPSTREAM_UNAVAILABLE";
  return "CATALOG_UNAVAILABLE";
}

// Never log request paths, IDs, GraphQL text, upstream errors or query strings.
export function routeGroup(path) {
  if (["/graphql","/v1/graphql","/hasura/v1/graphql"].includes(path)) return "graphql";
  if (path.startsWith("/catalog/data/")) return "snapshot";
  return /^\/(?:api\/v1\/)?(health|apps|packages|bundles|sources|patches|history|releases|refresh-jobs|refresh|catalog)(?:\/|$)/.exec(path)?.[1] ?? "other";
}
