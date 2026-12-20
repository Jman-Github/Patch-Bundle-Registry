import { appWithReferences, CatalogError, packageQueryMatcher } from "./catalog.js";

// One application can occur in several versions of the same source.
export function appVersionMatches(reference, query) {
  return matchesVersion(reference, query && query.toLowerCase());
}

function matchesVersion(reference, query) {
  if (!query) return true;
  return reference.unrestricted || reference.versions.some(version =>
    String(version).toLowerCase().includes(query));
}

function appReferenceFilter({ q = "", packageQuery = "", appVersion = "", exactAppVersion = false } = {}, candidates = false) {
  if (q.length > 512 || packageQuery.length > 512 || appVersion.length > 512)
    throw new CatalogError("Search text too long");
  const terms = q.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const versionQuery = !exactAppVersion && appVersion && appVersion.toLowerCase();
  const matchesPackage = packageQuery.trim() ? packageQueryMatcher(packageQuery) : null;
  // A name@version still constrains the name before we know the bundle's versions.
  const at = packageQuery.indexOf("@");
  const matchesCandidate = candidates && at >= 0 ? packageQueryMatcher(packageQuery.slice(0, at + 1)) : matchesPackage;
  return (app, eligible) => {
    // Some legacy lists contain human labels instead of Android package IDs.
    if (!/^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$/.test(app.package_name)) return [];
    if (terms.length) {
      const text = (app.app_name + " " + app.package_name).toLowerCase();
      if (!terms.every(term => text.includes(term))) return [];
    }
    return app.bundles.filter(reference => {
      if (eligible && !eligible.has(reference.bundle_id)) return false;
      if (candidates && reference.compatibility_unknown)
        return !matchesCandidate || matchesCandidate(app.package_name, app.app_name, app.versions ?? [], false);
      if (exactAppVersion && appVersion && !reference.unrestricted &&
          !reference.versions.includes(appVersion)) return false;
      if (versionQuery && !matchesVersion(reference, versionQuery)) return false;
      return !matchesPackage || matchesPackage(app.package_name, app.app_name, reference.versions, reference.unrestricted);
    });
  };
}

export function appBundleIds(apps, filters) {
  const matching = appReferenceFilter(filters, true);
  const ids = new Set();
  for (const app of apps) for (const reference of matching(app)) ids.add(reference.bundle_id);
  return ids;
}

export function filterApps(apps, bundles, filters) {
  const matching = appReferenceFilter(filters);
  const eligible = new Map(bundles.map(bundle => [bundle.id, bundle]));
  return apps.flatMap(app => {
    const references = matching(app, eligible).map(reference => ({ ...reference,
      metadata_status: eligible.get(reference.bundle_id).metadata_status }));
    if (!references.length) return [];
    return [{ ...appWithReferences(app, references), id: app.package_name,
      source_count: new Set(references.map(reference => eligible.get(reference.bundle_id).source_id)).size }];
  }).sort((left, right) => left.app_name.localeCompare(right.app_name) ||
    left.package_name.localeCompare(right.package_name));
}
