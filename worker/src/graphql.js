/* Independent implementation of the upstream read-only Hasura public role.
 * Reference: https://github.com/brosssh/revanced-external-bundles/blob/3a59398d667c83cd7033f859f3cb59237da92b3f/src/main/resources/hasura/metadata.json
 * No upstream backend source is incorporated. See docs/source-attribution.md.
 */
import {
  buildSchema, execute, getArgumentValues, getNamedType, getOperationAST, getVariableValues,
  GraphQLError, isListType, isNonNullType, parse, validate, valueFromASTUntyped
} from "graphql";
import site from "../../config/site.json" with {type:"json"};
import { AsyncLocalStorage } from "node:async_hooks";
import { createPostgresMatcher } from "./postgres-regex.js";
import { mergeJobs } from "./jobs.js";
import {d1Failure} from "./d1-guard.js";
import { bundlePageKey, queryKey } from "./d1-catalog.js";
import { createPostgresComparator } from "../../shared/postgres-collation.js";
import { streamArguments, streamBatch } from "./streaming.js";
import { CatalogError, checkPatchShardCount, compareValues, configureAggregateMatcher, configureCaseFolder, configureRegexMatcher, configureTextComparator, filterResult, isPublicPatch, matches, packagePages, pagination, selectRows, sortKeys } from "../../shared/catalog.js";

const regexContext = new AsyncLocalStorage();
const validatedQueries = new Map();
const MAX_VALIDATED_QUERIES = 64;
const defaultComparator = createPostgresComparator(site.postgres_locale ?? "en_US.utf8");
configureTextComparator((left,right) => (regexContext.getStore()?.compare ?? defaultComparator)(left,right));
configureRegexMatcher((value, pattern, operator) =>
  (regexContext.getStore() ?? createPostgresMatcher())(value, pattern, operator));
configureCaseFolder(value => (regexContext.getStore() ?? createPostgresMatcher()).fold(value));

const definitions = {
  source: { id: "Int", catalog_id: "String", url: "String", enabled: "Boolean",
    unavailable_reason: "String", host: "String", namespace: "String", repo: "String" },
  source_metadata: { id: "Int", source_fk: "Int", owner_name: "String", repo_name: "String",
    owner_avatar_url: "String", bundle_icon_url: "String", repo_description: "String", repo_stars: "Int",
    repo_pushed_at: "String", is_repo_archived: "Boolean" },
  bundle: { id: "Int", catalog_id: "String", source_fk: "Int", source_id: "String",
    bundle_type: "String", ecosystem: "String", version: "String", created_at: "String",
    description: "String", download_url: "String", signature_download_url: "String",
    file_hash: "String", icon_url: "String", owner_avatar_url: "String",
    is_prerelease: "Boolean", is_latest: "Boolean",
    need_patches_update: "Boolean", patcher_failure_fingerprint: "String",
    metadata_status: "String", patcher_runtime: "String", extraction_status: "String",
    patch_count: "Int", release_status: "String" },
  patch: { id: "Int", catalog_id: "String", bundle_fk: "Int", bundle_id: "String",
    source_id: "String", name: "String", description: "String", use: "Boolean", hidden: "Boolean",
    metadata_status: "String", patch_metadata_version: "String" },
  package: { id: "Int", name: "String", version: "String", app_name: "String", icon_url: "String" },
  patch_package: { package_fk: "Int", patch_fk: "Int", patch_id: "String" },
  refresh_jobs: { id: "Int", job_id: "String", job_type: "String", status: "String",
    error: "String", completed_at: "timestamptz", started_at: "timestamptz" }
};
// Omitted optional JSON fields have SQL NULL semantics in the public schema.
const scalarDefaults = Object.fromEntries(Object.entries(definitions).map(([kind, fields]) =>
  [kind, Object.fromEntries(Object.keys(fields).map(field => [field, null]))]));
function graphRow(kind, row) { return { ...scalarDefaults[kind], ...row, __kind: kind }; }

const objects = {
  source: { source_metadatum: "source_metadata" }, source_metadata: { source: "source" },
  bundle: { source: "source" }, patch: { bundle: "bundle" },
  patch_package: { package: "package", patch: "patch" }
};
const arrays = {
  source: { bundles: "bundle" }, bundle: { patches: "patch" },
  patch: { patch_packages: "patch_package" }, package: { patch_packages: "patch_package" }
};
const numericOperations = ["avg", "sum", "stddev", "stddev_pop", "stddev_samp",
  "variance", "var_pop", "var_samp"];
const scalarComparisons = ["String", "Int", "Float", "Boolean", "timestamptz"].map(type => {
  const text = type === "String" ? `
    _like: String, _ilike: String, _nlike: String, _nilike: String,
    _regex: String, _iregex: String, _nregex: String, _niregex: String,
    _similar: String, _nsimilar: String` : "";
  return `input ${type}_comparison_exp {
    _eq: ${type}, _neq: ${type}, _in: [${type}!], _nin: [${type}!],
    _is_null: Boolean, _gt: ${type}, _gte: ${type}, _lt: ${type}, _lte: ${type} ${text}
  }`;
}).join("\n");
const argsFor = name => `where: ${name}_bool_exp, order_by: [${name}_order_by!],
  limit: Int, offset: Int, distinct_on: [${name}_select_column!]`;
function schemaFor(name, fields) {
  const scalars = Object.entries(fields);
  const orderable = scalars.filter(([, type]) => type !== "Boolean");
  const numeric = scalars.filter(([, type]) => type === "Int");
  const booleans = scalars.filter(([, type]) => type === "Boolean");
  const objectFields = Object.entries(objects[name] ?? {});
  const arrayFields = Object.entries(arrays[name] ?? {});
  const extras = name === "bundle" ? "channels: [String!]!, import_urls: jsonb, release_url: String" :
    name === "patch" ? "options: jsonb, dependencies: [String!], compatiblePackages: jsonb" :
    name === "package" ? "versions: [String!]" : "";
  const aggregateDefs = ["min", "max", ...numericOperations].map(op => {
    const entries = op === "min" || op === "max" ? orderable : numeric;
    return entries.length ? `type ${name}_${op}_fields {
      ${entries.map(([key, type]) => key + ": " +
        (op === "sum" ? "bigint" : numericOperations.includes(op) ? "Float" : type)).join("\n")}
    }` : "";
  }).join("\n");
  const aggregateFields = ["min", "max", ...numericOperations].filter(op =>
    (op === "min" || op === "max" ? orderable : numeric).length)
    .map(op => `${op}: ${name}_${op}_fields`).join("\n");
  return `
    type ${name} {
      ${scalars.map(([key, type]) => key + ": " + type).join("\n")}
      ${objectFields.map(([key, type]) => key + ": " + type).join("\n")}
      ${arrayFields.map(([key, type]) => `${key}(${argsFor(type)}): [${type}!]!
        ${key}_aggregate(${argsFor(type)}): ${type}_aggregate!`).join("\n")}
      ${extras}
    }
    input ${name}_bool_exp {
      _and: [${name}_bool_exp!], _or: [${name}_bool_exp!], _not: ${name}_bool_exp
      ${scalars.map(([key, type]) => key + ": " + type + "_comparison_exp").join("\n")}
      ${[...objectFields, ...arrayFields].map(([key, type]) => key + ": " + type + "_bool_exp").join("\n")}
      ${arrayFields.map(([key, type]) => key + "_aggregate: " + type + "_aggregate_bool_exp").join("\n")}
    }
    input ${name}_order_by {
      ${scalars.map(([key]) => key + ": order_by").join("\n")}
      ${objectFields.map(([key, type]) => key + ": " + type + "_order_by").join("\n")}
      ${arrayFields.map(([key, type]) => key + "_aggregate: " + type + "_aggregate_order_by").join("\n")}
    }
    enum ${name}_select_column { ${scalars.map(([key]) => key).join(" ")} }
    ${aggregateDefs}
    input ${name}_aggregate_bool_exp {
      count: ${name}_aggregate_bool_exp_count
      ${booleans.length ? ["bool_and", "bool_or"].map(op =>
        op + ": " + name + "_aggregate_bool_exp_" + op).join("\n") : ""}
      ${numeric.length ? ["min", "max", ...numericOperations].map(op =>
        op + ": " + name + "_aggregate_bool_exp_" + op).join("\n") : ""}
    }
    ${booleans.length ? ["bool_and", "bool_or"].map(op => `
      enum ${name}_select_column_${name}_aggregate_bool_exp_${op}_arguments_columns {
        ${booleans.map(([key]) => key).join(" ")}
      }
      input ${name}_aggregate_bool_exp_${op} {
        arguments: ${name}_select_column_${name}_aggregate_bool_exp_${op}_arguments_columns!,
        distinct: Boolean, filter: ${name}_bool_exp, predicate: Boolean_comparison_exp!
      }`).join("\n") : ""}
    input ${name}_aggregate_bool_exp_count {
      arguments: [${name}_select_column!], distinct: Boolean,
      filter: ${name}_bool_exp, predicate: Int_comparison_exp!
    }
    ${numeric.length ? `enum ${name}_numeric_column { ${numeric.map(([key]) => key).join(" ")} }` : ""}
    ${numeric.length ? ["min", "max", ...numericOperations].map(op =>
      `input ${name}_aggregate_bool_exp_${op} {
        arguments: ${name}_numeric_column!, distinct: Boolean,
        filter: ${name}_bool_exp, predicate: Float_comparison_exp!
      }`).join("\n") : ""}
    type ${name}_aggregate_fields {
      count(columns: [${name}_select_column!], distinct: Boolean): Int!
      ${aggregateFields}
    }
    type ${name}_aggregate { aggregate: ${name}_aggregate_fields, nodes: [${name}!]! }
    input ${name}_aggregate_order_by {
      count: order_by
      ${["min", "max", ...numericOperations].filter(op =>
        (op === "min" || op === "max" ? orderable : numeric).length)
        .map(op => op + ": " + name + "_" + op + "_order_by").join("\n")}
    }
    ${["min", "max", ...numericOperations].map(op => {
      const entries = op === "min" || op === "max" ? orderable : numeric;
      return entries.length ? `input ${name}_${op}_order_by {
        ${entries.map(([key]) => key + ": order_by").join("\n")}
      }` : "";
    }).join("\n")}
  `;
}
const roots = Object.keys(definitions).flatMap(name => [
  `${name}(${argsFor(name)}${name === "patch" ? ", q: String, package_name: String, bundle_id: String" : ""}): [${name}!]!`,
  name === "patch_package" ? `${name}_by_pk(package_fk: Int!, patch_fk: Int!): ${name}` :
    `${name}_by_pk(id: Int!): ${name}`,
  name === "refresh_jobs" ? "" : `${name}_aggregate(${argsFor(name)}
    ${name === "patch" ? ", package_name: String, bundle_id: String" : ""}): ${name}_aggregate!`
]).join("\n");
const streams = Object.keys(definitions).map(name =>
  `${name}_stream(batch_size: Int!, cursor: [${name}_stream_cursor_input]!,
    where: ${name}_bool_exp): [${name}!]!`).join("\n");
const streamInputs = Object.entries(definitions).map(([name, fields]) => `
  input ${name}_stream_cursor_input {
    initial_value: ${name}_stream_cursor_value_input!, ordering: cursor_ordering
  }
  input ${name}_stream_cursor_value_input {
    ${Object.entries(fields).map(([key,type]) => key + ": " + type).join("\n")}
  }`).join("\n");
const historyArgs = "source_id: String, source: String, bundle_id: String, runtime: String, version: String, prerelease: Boolean, availability: String, from: String, to: String, order: String, limit: Int, after: String";
const historyRoots = `
  catalog_generation: String!
  historical_bundles(${argsFor("bundle")}, generation: String): [bundle!]!
  historical_patches(${argsFor("patch")}, generation: String): [patch!]!
  historical_packages(${argsFor("package")}, generation: String): [package!]!
  historical_patch_packages(${argsFor("patch_package")}, generation: String): [patch_package!]!
  historical_releases(${historyArgs}): historical_release_page!
  historical_release(id: String!): historical_release
  historical_apps(limit: Int, offset: Int, generation: String): [jsonb!]!
  historical_sources(limit: Int, offset: Int, generation: String): [historical_source!]!
`;
const historyTypes = `
  type historical_release {
    id: String!, source_id: String!, source_url: String!, upstream_id: String,
    name: String, tag: String, version: String, is_prerelease: Boolean!, draft: Boolean!,
    created_at: String, published_at: String, updated_at: String, first_seen_at: String,
    last_verified_at: String, changelog: String, release_notes: String,
    release_url: String, target_commitish: String, availability: String!,
    binary_archived: Boolean!, assets: jsonb, bundle_assets: jsonb, raw_metadata: jsonb,
    bundle_ids: [String!]!, runtimes: [String!]!, bundle_types: [String!]!,
    metadata_document_url: String, document(offset: Int, limit: Int): metadata_chunk!
  }
  type metadata_chunk { encoding: String!, data: String!, total_bytes: Int!, next_offset: Int }
  type historical_release_page {
    data: [historical_release!]!, next_cursor: String, generation: String!
  }
  type historical_source {
    source_id: String!, source_url: String!, checked_at: String, verified_at: String,
    status: String!, configured: Boolean!, required: Boolean, error: String, upstream_count: Int
  }
`;
export const schema = buildSchema(`
  scalar jsonb
  scalar bigint
  scalar timestamptz
  enum cursor_ordering { ASC DESC }
  ${streamInputs}
  enum order_by { asc desc asc_nulls_first asc_nulls_last desc_nulls_first desc_nulls_last }
  ${scalarComparisons}
  ${Object.entries(definitions).map(([name, fields]) => schemaFor(name, fields)).join("\n")}
  ${historyTypes}
  type query_root { ${roots} ${historyRoots} release(${argsFor("bundle")}): [bundle!]! }
  type subscription_root { ${roots} ${streams} release(${argsFor("bundle")}): [bundle!]! }
  schema { query: query_root, subscription: subscription_root }
`);
for (const name of ["jsonb", "timestamptz", "bigint"]) {
  const scalar = schema.getType(name);
  scalar.serialize = value => value;
  scalar.parseValue = value => value;
  scalar.parseLiteral = node => valueFromASTUntyped(node);
}

function containsKey(value, key) {
  return Boolean(value && typeof value === "object" &&
    (Object.hasOwn(value, key) || Object.values(value).some(v => containsKey(v, key))));
}
function usesPatchCount(value) {
  return value === "patch_count" || Boolean(value && typeof value === "object" &&
    (Object.hasOwn(value, "patch_count") || Object.values(value).some(usesPatchCount)));
}
function equality(where, path) {
  let value = where;
  for (const key of path) value = value?.[key];
  return value?._eq ?? undefined;
}
function indexedPackage(where) {
  const names = new Set();
  function visit(value) {
    if (!value || typeof value !== "object") return;
    const name = equality(value, ["patch_packages", "package", "name"]);
    if (name) names.add(name);
    // Only conjunctions constrain the returned patch itself. A predicate on
    // another patch through its bundle must not narrow this patch's packages.
    (value._and ?? []).forEach(visit);
  }
  visit(where);
  return names.size === 1 ? [...names][0] : undefined;
}
function varianceStatistic(op, count, squares) {
  const sample = ["stddev", "stddev_samp", "variance", "var_samp"].includes(op);
  if (count <= Number(sample)) return null;
  const variance = squares / (count - Number(sample));
  return op.startsWith("stddev") ? Math.sqrt(variance) : variance;
}
function aggregate(rows, args = {}, checkSelection) {
  if (args.limit != null && args.limit !== 0)
    pagination(args);
  const fullSet = !args.order_by && !args.distinct_on?.length && !args.offset &&
    (args.limit == null || args.limit >= rows.length);
  const data = args.limit === 0 ? [] : fullSet ?
    rows.filter(row => matches(row, args.where ?? {})) :
    selectRows(rows, { ...args, limit: args.limit ?? Math.max(1, rows.length) },
      Math.max(100, rows.length)).data;
  // Aggregate values share the node selection (including distinct, offset and limit).
  const values = {};
  let pending;
  const checkCounts = () => pending ??= checkSelection(data);
  const count = ({ columns, distinct } = {}) => {
    const counted = columns?.length ? data.filter(row => columns.every(c => row[c] != null)) : data;
    return distinct && columns?.length ? new Set(counted.map(row =>
      JSON.stringify(columns.map(c => row[c])))).size : counted.length;
  };
  values.count = options => checkSelection && options?.columns?.includes("patch_count") ?
    checkCounts().then(() => count(options)) : count(options);
  // Share scalar totals only inside this selected window. Keep the original
  // two-pass variance formula, but skip its second pass for sum and average.
  let totals;
  function statistic(key, op) {
    let stats = totals?.[key];
    if (!stats) {
      let sum = 0, count = 0;
      for (const row of data) {
        const value = row[key];
        if (value == null) continue;
        if (typeof value !== "number") return null;
        sum += value;
        count++;
      }
      if (!count) return null;
      stats = {sum, count, mean: sum / count};
      // Relationship ordering can see a patch count before visibility hydration.
      if (key !== "patch_count" || checkSelection) (totals ??= Object.create(null))[key] = stats;
    }
    if (op === "sum") return stats.sum;
    if (op === "avg") return stats.mean;
    if (stats.squares == null) {
      let squares = 0;
      for (const row of data) {
        const value = row[key];
        if (value != null) squares += (value - stats.mean) ** 2;
      }
      stats.squares = squares;
    }
    return varianceStatistic(op, stats.count, stats.squares);
  }
  for (const op of ["min", "max", ...numericOperations]) {
    let cachedFields;
    // A count-only query must not calculate every numerical aggregate for
    // every column. GraphQL resolves only the operation and field requested.
    Object.defineProperty(values, op, { enumerable: true, get() {
      if (cachedFields) return cachedFields;
      const fields = { __aggregateKind: rows[0]?.__kind };
      for (const key of Object.keys(definitions[rows[0]?.__kind] ?? {})) {
        let cached, resolved = false;
        const calculate = () => {
          if (resolved) return cached;
          if (op === "min" || op === "max") {
            const numbers = data.map(row => row[key]).filter(v => v != null);
            const timestamp = definitions[rows[0]?.__kind]?.[key] === "timestamptz";
            cached = !numbers.length ? null : numbers.reduce((a,b) => {
              const compared = compareValues(a,b,timestamp);
              return op === "min" ? (compared < 0 ? a : b) : (compared > 0 ? a : b);
            });
          } else cached = statistic(key, op);
          resolved = true;
          return cached;
        };
        Object.defineProperty(fields, key, { enumerable: true, get: checkSelection && key === "patch_count" ?
          () => checkCounts().then(calculate) : calculate });
      }
      return cachedFields = fields;
    } });
  }
  return { aggregate: values, nodes: () => args.limit === 0 ? [] : selectRows(rows, args).data };
}
configureAggregateMatcher((rows, condition) => {
  const results = Object.entries(condition).map(([op, args]) => {
    if (args == null) return true;
    let selected = rows.filter(row => matches(row, args.filter ?? {}));
    if (op === "count") {
      const value = aggregate(selected).aggregate.count({
        columns: args.arguments, distinct: args.distinct
      });
      return filterResult({ value }, { value: args.predicate });
    }
    if (args.distinct) {
      const seen = new Set();
      selected = selected.filter(row => {
        const value = row[args.arguments];
        if (seen.has(value)) return false;
        seen.add(value); return true;
      });
    }
    let value;
    if (op === "bool_and" || op === "bool_or") {
      // PostgreSQL ignores NULL inputs and yields NULL for an empty/all-NULL set.
      const values = selected.map(row => row[args.arguments]).filter(v => v != null);
      value = values.length ? (op === "bool_and" ? values.every(Boolean) : values.some(Boolean)) : null;
    } else value = aggregate(selected).aggregate[op]?.[args.arguments] ?? null;
    return filterResult({ value }, { value: args.predicate });
  });
  return results.includes(false) ? false : results.includes(null) ? null : true;
});
function selectionDirectives(node, variables) {
  let skip = false, include = true;
  for (const directive of node.directives ?? []) {
    const condition = directive.arguments?.find(arg => arg.name.value === "if");
    if (!condition) continue;
    if (directive.name.value === "skip") skip = valueFromASTUntyped(condition.value, variables);
    if (directive.name.value === "include") include = valueFromASTUntyped(condition.value, variables);
  }
  return {skip, include};
}
// Plan exactly the fields charged to this operation. The same fragment can be
// reached under different roots, with different visibility and list multipliers.
function checkedOperationFields(document, operation, variables, rootSizes = {}) {
  const fragments = new Map(document.definitions.filter(d => d.kind === "FragmentDefinition")
    .map(d => [d.name.value, d]));
  const fields = [];
  const bundleChildren = new Map();
  const bundleParents = new Set();
  let invalidDirective = false;
  let cost = 0;
  const typeLists = new Set(["fields", "inputFields", "interfaces", "possibleTypes", "enumValues"]);
  // Only empty expansions escape the field budget. Memoize them for this
  // operation's directives while still charging every selected spread.
  const emptyFragments = new Set();
  function walk(set, depth, multiplier, parentType, context = {}) {
    if (!set) return;
    const {aggregateLimit, typeListDepth = 0, root} = context;
    const introspectionType = parentType?.name?.startsWith("__");
    if (depth > (introspectionType ? 24 : 8))
      throw new CatalogError("GraphQL depth exceeds 8");
    for (const node of set.selections) {
      // GraphQL evaluates @skip first, regardless of the written order. A true
      // skip suppresses @include, but a false include cannot hide an invalid skip.
      if (node.directives?.length) {
        const {skip, include} = selectionDirectives(node, variables);
        if (skip === true) continue;
        if (skip == null || include == null) invalidDirective = true;
        if (include === false) continue;
      }
      if (node.kind === "FragmentSpread") {
        // Cycles were rejected during validation.
        const name = node.name.value;
        if (emptyFragments.has(name)) continue;
        const before = fields.length;
        walk(fragments.get(name)?.selectionSet, depth, multiplier, parentType, context);
        if (fields.length === before) emptyFragments.add(name);
      } else if (node.kind === "InlineFragment") {
        walk(node.selectionSet, depth, multiplier, parentType, context);
      } else {
        if (fields.length >= 300) throw new CatalogError("GraphQL field count exceeds 300");
        const fieldDef = parentType?.getFields?.()[node.name.value];
        fields.push({node, fieldDef, parentType, root: root ?? node});
        const sourceBundles = parentType?.name === "source" && ["bundles", "bundles_aggregate"].includes(node.name.value);
        if (sourceBundles) for (const parent of context.ancestors) bundleParents.add(parent);
        const bundlePatches = parentType?.name === "bundle" && ["patches", "patches_aggregate"].includes(node.name.value);
        if (context.bundleSelection && (sourceBundles || bundlePatches)) {
          const parent = context.bundleSelection;
          if (!bundleChildren.has(parent)) bundleChildren.set(parent, new Map());
          const children = bundleChildren.get(parent);
          children.set(node, !context.throughPatch || children.get(node));
        }
        const arg = node.arguments?.find(a => ["limit", "batch_size"].includes(a.name.value));
        const responseKey = node.alias?.value ?? node.name.value;
        const supplied = depth === 1 && Object.hasOwn(rootSizes, responseKey) ?
          rootSizes[responseKey] :
          (parentType?.name?.endsWith("_aggregate") && node.name.value === "nodes") ||
          (parentType?.name === "historical_release_page" && node.name.value === "data") ?
          aggregateLimit ?? 25 :
          arg ? valueFromASTUntyped(arg.value, variables) : 25;
        const fieldType = fieldDef?.type ??
          (node.name.value === "__schema" ? schema.getType("__Schema") :
           node.name.value === "__type" ? schema.getType("__Type") : undefined);
        const nullable = isNonNullType(fieldType) ? fieldType.ofType : fieldType;
        const isTypeList = parentType?.name === "__Type" && typeLists.has(node.name.value);
        const factor = isTypeList ? (typeListDepth > 0 ? 16 : 1) :
          introspectionType || node.name.value.startsWith("__") ? 1 :
          isListType(nullable) ? Math.max(1, Number(supplied ?? 25)) : 1;
        if (!Number.isInteger(factor) || factor < 0 || factor > 100)
          throw new CatalogError("GraphQL list limit must be 1–100");
        cost += multiplier;
        if (cost > 20000) throw new CatalogError("GraphQL query complexity exceeds 20000");
        const nextType = fieldType ? getNamedType(fieldType) : undefined;
        const nextLimit = nextType?.name?.endsWith("_aggregate") || nextType?.name === "historical_release_page" ?
          (arg ? valueFromASTUntyped(arg.value, variables) : 25) : undefined;
        // Patch links can return to the same patch and bundle. Crossing into
        // package breaks ownership because other bundles can share it.
        const sameOwner = bundlePatches || ["nodes", "source", "source_metadatum", "bundle", "patch",
          "patch_packages", "patch_packages_aggregate"].includes(node.name.value);
        walk(node.selectionSet, depth + 1, multiplier * factor, nextType, {
          ancestors: sourceBundles ? [] : [...(context.ancestors ?? []), node],
          bundleSelection: sourceBundles ? node : sameOwner ? context.bundleSelection : undefined,
          throughPatch: !sourceBundles && (bundlePatches || context.throughPatch),
          aggregateLimit: nextLimit, typeListDepth: typeListDepth + Number(isTypeList), root: root ?? node
        });
      }
    }
  }
  walk(operation.selectionSet, 1, 1,
    operation.operation === "subscription" ? schema.getSubscriptionType() : schema.getQueryType());
  return {fields, invalidDirective, bundleChildren, bundleParents};
}

function needsBundleDescriptions(fields, variables) {
  function inputUsesDescription(type, value) {
    type = type && getNamedType(type);
    if (!type || value == null) return false;
    if (Array.isArray(value)) return value.some(item => inputUsesDescription(type, item));
    // DISTINCT and aggregate count refer to scalar columns through an enum,
    // and streaming cursors use a separate input type.
    if (type.name === "bundle_select_column") return value === "description";
    if (typeof value !== "object" || !type.getFields) return false;
    const fields = type.getFields();
    return Object.entries(value).some(([key, item]) =>
      ((type.name === "bundle_bool_exp" || type.name === "bundle_order_by") &&
        key === "description") ||
      (["bundle_min_order_by", "bundle_max_order_by"].includes(type.name) &&
        key === "description") ||
      (type.name === "bundle_stream_cursor_value_input" &&
        key === "description" && item != null) ||
      (fields[key] && inputUsesDescription(fields[key].type, item)));
  }
  return fields.some(({node, fieldDef, parentType}) => {
    if (node.name.value === "description" &&
        ["bundle_min_fields", "bundle_max_fields"].includes(parentType?.name)) return true;
    return fieldDef && node.arguments?.some(arg => {
      const argType = fieldDef.args.find(input => input.name === arg.name.value)?.type;
      return inputUsesDescription(argType, valueFromASTUntyped(arg.value, variables));
    });
  });
}

export function withPostgresLocale(locale, callback) {
  const matcher = createPostgresMatcher(locale);
  matcher.compare = createPostgresComparator(locale);
  return regexContext.run(matcher, callback);
}
export async function runGraphQL(catalog, payload, options = {}) {
  const result = await withPostgresLocale(catalog.regexLocale ?? site.postgres_locale ?? "en_US.utf8",
    () => executeQuery(catalog, payload, options));
  // GraphQL wraps resolver exceptions as field errors. Preserve only the
  // guard's classified failures for HTTP fallback and stream recovery.
  for (const error of result.errors ?? []) {
    if (d1Failure(error.originalError)) throw error.originalError;
  }
  return result;
}
export function subscriptionPayload(payload) {
  if (!payload || typeof payload.query !== "string" || payload.query.length > 20000)
    throw new CatalogError("Expected a GraphQL operation of at most 20000 characters");
  const document = parse(payload.query, { maxTokens: 4000 });
  const operation = getOperationAST(document, payload.operationName);
  if (!operation || !["query", "subscription"].includes(operation.operation))
    throw new CatalogError("Only read-only queries and subscriptions are supported");
  const errors = validate(schema, document);
  if (errors.length) throw new CatalogError(errors.map(error => error.message).join("; "));
  const stream = operation.operation === "subscription";
  return { payload, stream, document, operation };
}
export function prepareGraphQL(payload, subscription = false) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload) ||
      (payload.variables != null && (typeof payload.variables !== "object" || Array.isArray(payload.variables))) ||
      (payload.operationName != null && typeof payload.operationName !== "string"))
    throw new CatalogError("Expected one GraphQL query object with optional variables and operationName");
  if (typeof payload.query !== "string" || payload.query.length > 20000)
    throw new CatalogError("GraphQL query must contain at most 20000 characters");
  const cached = validatedQueries.get(payload.query);
  let document = cached;
  if (!document) {
    try { document = parse(payload.query, { maxTokens: 4000 }); }
    catch (error) { throw new CatalogError(error.message); }
  }
  const operation = getOperationAST(document, payload.operationName);
  if (!operation || (operation.operation !== "query" &&
      !(operation.operation === "subscription" && subscription)))
    throw new CatalogError("Only named or unambiguous read-only queries are supported");
  if (!cached) {
    const errors = validate(schema, document);
    if (errors.length) return { errors: errors.map(e => ({ message: e.message })) };
  }
  if (payload.query.length <= 4096) {
    validatedQueries.delete(payload.query);
    if (validatedQueries.size >= MAX_VALIDATED_QUERIES)
      validatedQueries.delete(validatedQueries.keys().next().value);
    validatedQueries.set(payload.query, document);
  }
  const variables = getVariableValues(schema, operation.variableDefinitions ?? [], payload.variables ?? {});
  if (variables.errors) return { errors: variables.errors.map(e => ({ message: e.message })) };
  return {document,operation,variables};
}
async function executeQuery(catalog, payload, options) {
  const preparedQuery = options.preparedQuery ?? prepareGraphQL(payload,options.subscription);
  if (preparedQuery.errors) return preparedQuery;
  const {document,operation,variables} = preparedQuery;
  const {fields, invalidDirective, bundleChildren, bundleParents} = checkedOperationFields(document, operation, variables.coerced);
  const live = fields.some(({node}) => node.name.value === "refresh_jobs" || node.name.value === "refresh_jobs_by_pk");
  if (operation.operation === "query" && !live) options.onCacheableQuery?.();
  // Compatibility lookups, scans and visibility checks share one budget across aliases.
  const chargedShards = new Set();
  function chargeShards(pages) {
    for (const page of pages) {
      if (chargedShards.has(page)) continue;
      checkPatchShardCount(chargedShards.size + 1);
      chargedShards.add(page);
    }
  }
  if (catalog.graph) {
    const usesCounts = fields.some(({node, root}) => !root.name.value.startsWith("historical_") &&
      (node.name.value === "patch_count" || node.arguments?.some(arg =>
        usesPatchCount(valueFromASTUntyped(arg.value, variables.coerced)))));
    const planned = await catalog.graph(schema, document, fields, variables.coerced, payload, aggregate, chargeShards,
      usesCounts, invalidDirective);
    if (planned) return planned;
  }
  const needsPackageLinks = fields.some(({node}) => node.name.value.startsWith("patch_package") ||
    node.arguments?.some(arg => {
      const value = valueFromASTUntyped(arg.value, variables.coerced);
      return containsKey(value, "patch_packages") || containsKey(value, "patch_packages_aggregate");
    }));
  const sourceMap = new Map(), bundleMap = new Map();
  const tables = { source: [], bundle: [], source_metadata: [] };
  let bundleRows = [];
  const useD1Inventory = catalog.graphInventory && !catalog.document?.patchIndexesAligned;
  let graphPromise, descriptionsPromise;
  function addSource(row, i) {
    const source = { ...graphRow("source", row), id: row.legacy_id ?? i + 1,
      catalog_id: row.id, unavailable_reason: row.unavailable_reason ?? null, bundles: [] };
    const metadata = { ...graphRow("source_metadata", row.source_metadatum),
      id: row.source_metadatum?.id ?? i + 1, source_fk: source.id, source };
    source.source_metadatum = metadata;
    lazyAggregateOrder(source, "bundles");
    sourceMap.set(row.id, source);
    tables.source.push(source); tables.source_metadata.push(metadata);
  }
  function addBundle(row, i) {
    const source = sourceMap.get(row.source_id);
    const bundle = { ...graphRow("bundle", row), id: row.legacy_id ?? i + 1,
      catalog_id: row.id, source_fk: source.id, source, patches: [],
      patcher_failure_fingerprint: row.patcher_failure_fingerprint ?? null };
    lazyAggregateOrder(bundle, "patches");
    bundleMap.set(row.id, bundle); source.bundles.push(bundle); tables.bundle.push(bundle);
  }
  async function ensureGraph() {
    graphPromise ??= (async () => {
      // A recovered D1 generation can add or retire entire sources and bundles.
      // Publish the complete graph once, before any sibling can select from it.
      if (useD1Inventory) {
        const inventory = await catalog.graphInventory();
        inventory.sources.forEach(addSource);
        bundleRows = inventory.bundles;
        bundleRows.forEach(addBundle);
        return;
      }
      const sourceRows = await catalog.sources();
      bundleRows = await catalog.bundles({graphql: true});
      sourceRows.forEach(addSource);
      bundleRows.forEach(addBundle);
    })();
    return graphPromise;
  }
  async function ensureDescriptions() {
    await ensureGraph();
    if (!catalog.manifest.files["graphql-bundle-descriptions.json"]) return;
    descriptionsPromise ??= (async () => {
      const descriptions = await catalog.file("graphql-bundle-descriptions.json");
      for (const bundle of tables.bundle)
        bundle.description = descriptions[bundle.catalog_id] ?? null;
    })();
    await descriptionsPromise;
  }
  if (!useD1Inventory && needsBundleDescriptions(fields, variables.coerced))
    await ensureDescriptions();
  // A hidden maximum says nothing about loader exclusions or retired bundles.
  // Only the publisher's complete visibility contract permits skipping postings.
  async function certifiedStats() {
    if (!catalog.manifest.files["patch-statistics.json"]) return null;
    const stats = await catalog.file("patch-statistics.json");
    return stats.public_index_version === 1 ? stats : null;
  }
  async function needsPatchVisibilityCheck() {
    return !catalog.rows && !await certifiedStats();
  }
  let allIndexedPages;
  function indexedPages(index, ids) {
    if (!index.patch_ids) return null;
    if (ids) return new Set(ids.flatMap(id => index.patch_ids[id] ?? []));
    // Avoid sorting every numeric ID for unfiltered windows. Pages are already ordered.
    if (!allIndexedPages) {
      allIndexedPages = new Set();
      for (const id of Object.keys(index.patch_ids))
        for (const page of index.patch_ids[id]) allIndexedPages.add(page);
    }
    return allIndexedPages;
  }
  // Bound patch I/O per operation, not per alias. Only pending pages are
  // shared: a deep search must not retain all its intermediate candidates.
  const pendingReads = new Map(), readQueue = [];
  const fullBatch = 1000, patchRowBudget = 100000;
  let activeReads = 0, scannedPatchRows = 0, reservedRows = 0;
  function scheduleRead(maximum, read, emptyPage) {
    return new Promise((resolve, reject) => {
      readQueue.push({maximum, read, emptyPage, resolve, reject});
      dispatchReads();
    });
  }
  function dispatchReads() {
    while (readQueue.length && activeReads < 4) {
      const {maximum, read, emptyPage, resolve, reject} = readQueue[0];
      const remaining = patchRowBudget - scannedPatchRows;
      // Wait for sparse reads to release unused capacity before shrinking a page.
      if (maximum && reservedRows && remaining < reservedRows + maximum) return;
      readQueue.shift();
      const limit = Math.min(maximum, remaining);
      reservedRows += limit;
      activeReads++;
      readPage(read, maximum, limit, emptyPage).then(resolve, reject).finally(() => {
        reservedRows -= limit;
        activeReads--;
        dispatchReads();
      });
    }
  }
  async function readPage(read, maximum, limit, emptyPage) {
    if (!maximum) return read();
    if (limit <= 0) {
      // A scalar probe can prove the page is empty without reading another candidate.
      const page = await emptyPage?.();
      if (page != null) return page;
      throw new CatalogError("Query exceeds database budget",422);
    }
    const page = await read(limit);
    chargePatchRows(Array.isArray(page) ? page.length : page.scanned ?? page.rows.length);
    return page;
  }
  function readPatchRows(args, firstPage = false) {
    // bundle_rows is the same operation inventory, not part of the filter.
    const {bundle_rows, ...filter} = args;
    const key = catalog.patchReadKey?.(filter) ?? queryKey(filter);
    if (!pendingReads.has(key)) {
      const page = catalog.scheduledPatchRows ?
        catalog.scheduledPatchRows({...args, chargeShards}, scheduleRead, firstPage) :
        scheduleRead(0, () => catalog.patchRows({...args, chargeShards}));
      pendingReads.set(key, page.finally(() => pendingReads.delete(key)));
    }
    return pendingReads.get(key);
  }
  const verifiedShards = new Map();
  let visibleBundles;
  function verifiedShard(page) {
    if (!verifiedShards.has(page)) {
      chargeShards([page]);
      // Scalar package windows need bundle visibility, not the release descriptions.
      visibleBundles ??= graphPromise ? graphPromise.then(() => bundleMap) :
        catalog.bundles({compact: true, graphql: true}).then(rows => new Set(rows.map(row => row.id)));
      verifiedShards.set(page, Promise.all([visibleBundles, catalog.file(page)])
        .then(([bundles, rows]) => rows.filter(row => isPublicPatch(row, bundles))));
    }
    return verifiedShards.get(page);
  }
  async function legacyPackageRows() {
    const summaries = await catalog.file("packages.json");
    const rows = summaries.flatMap(p =>
      (p.versions.length ? p.versions : [null]).map(version => ({...p, version})));
    // A summary can omit unrestricted links when another patch lists versions.
    // Append candidates after all original IDs. Only a public link can expose one.
    let id = rows.reduce((max, row) => Math.max(max, row.id ?? 0), rows.length);
    for (const pkg of summaries) if (pkg.versions.length && !pkg.versions.includes(null))
      rows.push({...pkg, id: ++id, version: null});
    return rows;
  }
  let packagePromise, verifyPackageLinks;
  const visiblePackages = new Map();
  function packageRow(row, i) {
    const key = JSON.stringify([row.name, row.version]);
    // A partial D1 lookup and a concurrent root must attach links to the same object.
    if (catalog.scan && visiblePackages.has(key)) return visiblePackages.get(key);
    const pkg = { ...graphRow("package", row), id: row.id ?? i + 1, versions: null, patch_packages: [] };
    lazyAggregateOrder(pkg, "patch_packages");
    if (catalog.scan) visiblePackages.set(key, pkg);
    return pkg;
  }
  const missingPackages = new Map();
  let packageRead;
  async function readLinkedPackages() {
    // Collect sibling resolvers before slicing. Keep in-flight keys in the map
    // so later parents can join the read and fill the remaining batches.
    await Promise.resolve();
    try {
      let batch = [], visited = 0;
      for (const pair of missingPackages.values()) {
        // Leave room for visibility filters in D1's binding budget.
        batch.push(pair);
        visited++;
        if (batch.length < 40 && visited < missingPackages.size) continue;
        const found = await catalog.scan("package", {_or: batch});
        found.forEach(packageRow);
        batch = [];
      }
      return visiblePackages;
    } finally {
      missingPackages.clear();
      packageRead = undefined;
    }
  }
  async function linkedPackages(rows) {
    if (!catalog.scan || packagePromise) return packages();
    let needsRead = false;
    for (const row of rows) for (const {name, versions} of row.packages)
      for (const version of versions.length ? versions : [null]) {
        const key = JSON.stringify([name, version]);
        if (visiblePackages.has(key)) continue;
        needsRead = true;
        if (!missingPackages.has(key)) missingPackages.set(key, {
          name: {_eq: name}, version: version == null ? {_is_null: true} : {_eq: version}
        });
      }
    if (!needsRead) return visiblePackages;
    return packageRead ??= readLinkedPackages();
  }
  async function packages() {
    packagePromise ??= (async () => {
      // Snapshot records can include versions linked only to non-public patches.
      // Share one paged D1 visibility check across roots and relationship lookups.
      const rows = catalog.scan ? await catalog.scan("package") :
        catalog.manifest.files["package-records.json"] ? await catalog.file("package-records.json") :
        await legacyPackageRows();
      const stats = !catalog.scan && catalog.manifest.files["package-records.json"] ? await certifiedStats() : null;
      const excluded = Array.isArray(stats?.excluded_package_ids) ? new Set(stats.excluded_package_ids) : null;
      verifyPackageLinks = !catalog.scan && !excluded;
      // A legacy versions array includes siblings whose links have not been verified.
      tables.package = rows.filter(row => !excluded?.has(row.id)).map(packageRow);
      return new Map(tables.package.map(row => [JSON.stringify([row.name, row.version]), row]));
    })();
    return packagePromise;
  }
  const packageLinksByShard = new Map();
  async function verifiedPackages(args, window) {
    if (args.limit === 0) return [];
    const {limit, offset} = pagination(args);
    const needed = window && !args.distinct_on?.length ? offset + limit : Infinity;
    // Scalar filters and ordering can narrow the candidates before visibility.
    // Distinct, offsets and limits must only consume verified versions.
    const size = Math.max(1, tables.package.length);
    const {data: candidates} = selectRows(tables.package,
      {where: args.where, order_by: args.order_by, limit: size}, size);
    if (!candidates.length) return [];
    const index = await catalog.patchIndex();
    const scope = indexedPages(index);
    const rows = [];
    for (const row of candidates) {
      const key = JSON.stringify([row.name, row.version]);
      const pages = packagePages(index, row.name);
      for (const page of pages) {
        if (scope && !scope.has(page)) continue;
        if (!packageLinksByShard.has(page)) packageLinksByShard.set(page, verifiedShard(page).then(patches => {
          const linked = new Set();
          for (const patch of patches) for (const pkg of patch.packages)
            for (const version of pkg.versions.length ? pkg.versions : [null])
              linked.add(JSON.stringify([pkg.name, version]));
          return linked;
        }));
        if ((await packageLinksByShard.get(page)).has(key)) {
          rows.push(row);
          break;
        }
      }
      if (rows.length === needed) break;
    }
    return rows;
  }
  const patchesByHash = new Map();
  const patchOwners = new Map();
  async function joinPatches(rows, retain = true) {
    if (!rows.length) return [];
    // Scalar patch fields and bundle relationships do not need the entire
    // package table. Load and link it only for package relationship queries.
    const packageMap = needsPackageLinks ? await linkedPackages(rows) : null;
    return rows.map(row => {
      if (patchesByHash.has(row.id)) return patchesByHash.get(row.id);
      const bundle = bundleMap.get(row.bundle_id);
      if (!bundle) throw new CatalogError("Bundle relationship index unavailable", 503);
      const patch = { ...graphRow("patch", row), id: row.legacy_id ?? patchesByHash.size + 1,
        catalog_id: row.id, bundle_fk: bundle.id, bundle, patch_packages: [] };
      lazyAggregateOrder(patch, "patch_packages");
      if (packageMap) {
        // Compatibility entries can overlap. The publisher keys links by (patch_fk, package_fk).
        const linkedPackageIds = new Set();
        for (const pkg of row.packages) for (const version of pkg.versions.length ? pkg.versions : [null]) {
          const packageRow = packageMap.get(JSON.stringify([pkg.name, version]));
          if (!packageRow) throw new CatalogError("Package relationship index unavailable", 503);
          if (linkedPackageIds.has(packageRow.id)) continue;
          linkedPackageIds.add(packageRow.id);
          const link = { __kind: "patch_package", package_fk: packageRow.id, patch_fk: patch.id,
            patch_id: row.id, package: packageRow, patch };
          patch.patch_packages.push(link);
          if (retain) packageRow.patch_packages.push(link);
        }
      }
      if (retain) {
        // Snapshot searches and D1 windows share this cache. Resolve the same
        // original JSON whichever alias arrives first, only if it is selected.
        if (row.catalog_id && catalog.patchCompatibility)
          patch.compatiblePackages = () => catalog.patchCompatibility(row, chargeShards);
        patchesByHash.set(row.id, patch);
        if (useD1Inventory && row.legacy_id != null) patchOwners.set(row.legacy_id, bundle);
        bundle.patches.push(patch);
      }
      return patch;
    });
  }
  function aggregateOrder(rows) {
    let computed;
    const value = { count: rows.length };
    for (const op of ["min", "max", ...numericOperations])
      Object.defineProperty(value, op, { get() {
        // Ordering by a relationship's count needs only its length.
        computed ??= aggregate(rows).aggregate;
        return computed[op];
      } });
    return value;
  }
  function lazyAggregateOrder(row, relation) {
    let count = -1, cached;
    Object.defineProperty(row, relation + "_aggregate", { get() {
      // Relationship hydration can append rows after the first lookup.
      if (row[relation].length !== count) {
        count = row[relation].length;
        cached = aggregateOrder(row[relation]);
      }
      return cached;
    } });
  }
  function positive(where, path) {
    // Direct predicates and conjunctions remain mandatory alongside OR/NOT predicates.
    // Never descend into an OR/NOT branch when deriving an index constraint.
    if (!where || typeof where !== "object") return;
    const direct = path.length ?
      positive(where[path[0]], path.slice(1)) : where._eq;
    if (direct != null) return direct;
    for (const nested of where?._and ?? []) {
      const value = positive(nested, path);
      if (value != null) return value;
    }
  }
  function mandatoryIn(where, path) {
    // Each equality/IN predicate outside OR/NOT is a necessary constraint.
    // Intersect all conjuncts instead of taking the first (possibly broad)
    // list, including inside relationship-level conjunctions.
    if (!where || typeof where !== "object") return;
    const necessary = [];
    if (path.length) {
      const direct = mandatoryIn(where[path[0]], path.slice(1));
      if (direct) necessary.push(direct);
    } else {
      if (Array.isArray(where._in)) necessary.push(where._in);
      if (where._eq != null) necessary.push([where._eq]);
    }
    for (const nested of where._and ?? []) {
      const values = mandatoryIn(nested, path);
      if (values) necessary.push(values);
    }
    if (necessary.length)
      return necessary.reduce((intersection, values) =>
        intersection.filter(value => values.includes(value)));
  }
  function mandatoryBundleDescriptions(where) {
    // Only predicates outside OR/NOT are safe constraints for patch shards.
    function withinBundle(bundle) {
      return [...(bundle?.description ? [bundle.description] : []),
        ...(bundle?._and ?? []).flatMap(withinBundle)];
    }
    return [...withinBundle(where?.bundle),
      ...(where?._and ?? []).flatMap(mandatoryBundleDescriptions)];
  }
  function bundleIdsMatchingDescriptions(where, ids, key) {
    const descriptions = mandatoryBundleDescriptions(where);
    if (!descriptions.length) return ids;
    const eligible = new Set(tables.bundle.filter(bundle =>
      descriptions.every(condition => matches(bundle, { description: condition })))
      .map(bundle => bundle[key]));
    return ids ? ids.filter(id => eligible.has(id)) : [...eligible];
  }
  function patchBundleScope(args, scopedBundle, parentKind, estimate = false) {
    const where = args.where ?? {};
    const numericBundle = parentKind === "bundle" ? positive(where, ["id"]) : undefined;
    const canonicalBundle = args.bundle_id ?? positive(where, ["bundle_id"]) ??
      positive(where, ["bundle", "catalog_id"]);
    const sourceUrl = (parentKind === "source" ? positive(where, ["url"]) : undefined) ??
      positive(where, ["bundle", "source", "url"]) ?? positive(where, ["source", "url"]);
    const metadataId = parentKind === "source_metadata" ? positive(where, ["id"]) : undefined;
    const sourceId = (parentKind === "source" ? positive(where, ["id"]) : undefined) ??
      (metadataId != null ? tables.source_metadata.find(row => row.id === metadataId)?.source_fk : undefined) ??
      positive(where, ["bundle", "source_fk"]) ?? positive(where, ["source_fk"]);
    let ids = scopedBundle ? [scopedBundle.catalog_id] : canonicalBundle ? [canonicalBundle] : undefined;
    const foreignKeyIds = mandatoryIn(where, ["bundle_fk"]);
    const relationshipIds = mandatoryIn(where, ["bundle", "id"]);
    // These are predicates on the same numeric bundle ID. Both must hold,
    // even when each path appears in a separate conjunctive branch.
    const numericBundleList = foreignKeyIds && relationshipIds ?
      foreignKeyIds.filter(id => relationshipIds.includes(id)) :
      foreignKeyIds ?? relationshipIds;
    if (!parentKind && catalog.rows && !catalog.document?.patchIndexesAligned) {
      // ensureGraph loaded the current visible D1 bundles, including recovered rows.
      // Match descriptions there so even non-SQL predicates narrow the foreign keys.
      const bundle = {};
      if (sourceId != null) bundle.source_fk = {_eq: sourceId};
      if (sourceUrl) bundle.source = {url: {_eq: sourceUrl}};
      return {bundle_ids: ids, bundle_fks: estimate ? numericBundleList : bundleIdsMatchingDescriptions(where, numericBundleList, "id"),
        bundle_where: Object.keys(bundle).length ? bundle : undefined};
    }
    if (!ids && (numericBundle != null || sourceUrl || sourceId != null))
      ids = tables.bundle.filter(b => (numericBundle == null || b.id === numericBundle) &&
        (!sourceUrl || b.source.url === sourceUrl) && (sourceId == null || b.source_fk === sourceId))
        .map(b => b.catalog_id);
    if (numericBundleList) {
      const eligible = new Set(tables.bundle.filter(bundle =>
        numericBundleList.includes(bundle.id)).map(bundle => bundle.catalog_id));
      ids = ids ? ids.filter(id => eligible.has(id)) : [...eligible];
    }
    return {bundle_ids: estimate ? ids : bundleIdsMatchingDescriptions(where, ids, "catalog_id")};
  }
  // Cache complete reads as references into the joined graph. Hold a fused
  // parent lookup separately only until its selected child starts joining.
  const patchLoads = new Map();
  const prefetchedBundles = new Map();
  function loadPatchGraph(filter) {
    const args = {all:true, ...filter, include_unverified:true, bundle_rows:bundleRows};
    const load = () => readPatchRows(args).then(page => joinPatches(page.rows));
    if (!catalog.scheduledPatchRows || catalog.usesPatchShards(args)) return load();
    const key = catalog.patchReadKey(filter);
    if (!patchLoads.has(key)) {
      const rows = prefetchedBundles.get(key) ?? (filter.bundle_ids?.length === 1 &&
        catalog.filterBundlePatches(prefetchedBundles.get(catalog.patchReadKey({bundle_ids:filter.bundle_ids})),
          filter, bundleMap.get(filter.bundle_ids[0])));
      const pending = rows ? joinPatches(rows) : load();
      prefetchedBundles.delete(key);
      patchLoads.set(key, pending);
      // Only a whole-bundle SQL read proves coverage, including empty bundles.
      // A filtered page can return patches for every bundle and still omit peers.
      if (useD1Inventory && key === catalog.patchReadKey({bundle_ids:filter.bundle_ids})) {
        for (const id of filter.bundle_ids ?? bundleMap.keys()) relationLoads.set("bundle:" + id, pending);
      }
    }
    return patchLoads.get(key);
  }
  function patchReadPlan(args, scope, scopedPackage, parentKind) {
    const where = args.where ?? {};
    const exactName = parentKind || catalog.rows ? undefined : positive(where, ["name"]);
    const patchId = parentKind ? undefined : positive(where, ["id"]);
    const filter = {
      ...scope, package: scopedPackage ?? args.package_name ?? indexedPackage(where),
      patch_id: patchId, patch_ids: args.patch_ids ??
        (catalog.rows && !parentKind && patchId == null ? mandatoryIn(where, ["id"]) : undefined),
      patch_names: catalog.rows && !parentKind ? mandatoryIn(where, ["name"]) : undefined,
      // An exact name is a mandatory substring of the indexed patch text.
      // Let the trigram index narrow shards before applying the full predicate.
      q: args.q ?? (typeof exactName === "string" && [...exactName].length >= 3 ? exactName : "") };
    const siblings = containsKey(where, "patches") || containsKey(where, "patches_aggregate") ||
      containsKey(args.order_by, "patches_aggregate");
    const acrossSource = siblings && (containsKey(where, "bundles") || containsKey(args.order_by, "bundles_aggregate"));
    return {filter, siblings, acrossSource};
  }
  async function loadPatches(args, scopedBundle, scopedPackage, parentKind) {
    await ensureGraph();
    const relation = scopedBundle && useD1Inventory && "bundle:" + scopedBundle.catalog_id;
    let complete = scopedBundle && (sourcePatchLoads.get(scopedBundle.source) ??
      (relation && relationLoads.get(relation)));
    let plan;
    if (!complete) {
      const scope = patchBundleScope(args, scopedBundle, parentKind);
      plan = patchReadPlan(args, scope, scopedPackage, parentKind);
      if (relation && catalog.patchReadKey(plan.filter) !== catalog.patchReadKey({bundle_ids:[scopedBundle.catalog_id]})) {
        // Let active whole-bundle siblings register their joins in this resolver
        // turn. A skipped or unreachable sibling never widens a scoped SQL read.
        await Promise.resolve();
        complete = relationLoads.get(relation);
      }
    }
    if (complete) {
      // Each alias still runs prepared() to hydrate its own filter and order.
      await complete;
      return scopedBundle.patches;
    }
    const {filter, siblings, acrossSource} = plan;
    const rows = await loadPatchGraph(filter);
    if (siblings) {
      // A predicate on another patch needs complete sibling rows. Scope that
      // hydration to the selected bundles, or their sources when source.bundles
      // is traversed, without narrowing the patch rows returned by this query.
      let relatedIds = filter.bundle_ids ?? [...new Set(rows.map(row => row.bundle_id))];
      if (acrossSource) {
        const owners = new Set(relatedIds.map(id => bundleMap.get(id)?.source_fk));
        relatedIds = tables.bundle.filter(bundle => owners.has(bundle.source_fk))
          .map(bundle => bundle.catalog_id);
      }
      if (useD1Inventory) await hydrateBundles(relatedIds);
      else await loadPatchGraph({bundle_ids:relatedIds});
    }
    return rows.slice();
  }
  const relationLoads = new Map();
  function hydrateBundles(ids) {
    const missing = ids.filter(id => !relationLoads.has("bundle:" + id));
    if (missing.length) {
      const pending = loadPatchGraph({bundle_ids:missing});
      for (const id of missing) relationLoads.set("bundle:" + id, pending);
    }
    return Promise.all(new Set(ids.map(id => relationLoads.get("bundle:" + id))));
  }
  const archivedRelations = new WeakMap();
  // A scalar projection needs only the selected window. Comparisons, distinct
  // and aggregate operands must see public counts before they consume rows.
  async function checkCounts(rows) {
    if (catalog.rows || rows[0]?.__kind !== "bundle" || rows[0].__archived) return;
    const inventory = await catalog.bundleInventory(rows, undefined, undefined, chargeShards);
    if (inventory.size) for (const row of rows) row.patch_count = catalog.checkedBundle(row).patch_count;
  }
  const checkAggregate = catalog.rows ? null : checkCounts;
  function narrowed(rows, condition) {
    // Mandatory equalities keep source/package filters within their shard scope.
    // Nullable comparisons cannot prune rows: SQL UNKNOWN may still combine
    // with a false relationship predicate under NOT.
    for (const key of Object.keys(definitions[rows[0]?.__kind] ?? {})) {
      if (!rows.length) break;
      if (key === "patch_count" && !catalog.rows && !rows[0].__archived) continue;
      const expected = positive(condition, [key]);
      if (expected != null && rows.every(row => row[key] != null))
        rows = rows.filter(row => matches(row, {[key]:{_eq:expected}}));
      else if (key === "id" && rows[0].__kind === "bundle") {
        const ids = mandatoryIn(condition, [key]);
        if (ids) {
          const allowed = new Set(ids);
          rows = rows.filter(row => allowed.has(row.id));
        }
      }
    }
    return rows;
  }
  async function hydrateRelations(rows, condition) {
    if (!rows.length || !condition || typeof condition !== "object") return;
    if (Array.isArray(condition)) {
      for (const part of condition) await hydrateRelations(rows, part);
      return;
    }
    // The outer selection is narrowed in prepared(). Inside OR or NOT an archived
    // row may still need the relationship even when a sibling equality is false.
    if (!rows[0].__archived) rows = narrowed(rows, condition);
    if (!rows.length) return;
    const kind = rows[0].__kind;
    if (kind === "bundle" && Object.hasOwn(condition, "patch_count")) await checkCounts(rows);
    for (const [key, value] of Object.entries(condition)) {
      if (key === "_and" || key === "_or") {
        for (const part of value ?? []) await hydrateRelations(rows, part);
        continue;
      }
      if (key === "_not") { await hydrateRelations(rows, value); continue; }
      const isAggregate = key.endsWith("_aggregate");
      const relation = isAggregate ? key.slice(0, -10) : key;
      if (!arrays[kind]?.[relation] && !objects[kind]?.[relation]) continue;
      // Reverse relationships must include peers outside the outer query's
      // patch/bundle scope. Load only the referenced bundle or package shards.
      if (rows[0].__archived) {
        const missing = rows.filter(row => !archivedRelations.get(row)?.has(relation));
        if (missing.length) {
          await catalog.hydrateHistorical(missing, relation, graphRow);
          for (const row of missing) {
            if (!archivedRelations.has(row)) archivedRelations.set(row, new Set());
            archivedRelations.get(row).add(relation);
            if (arrays[kind]?.[relation]) lazyAggregateOrder(row, relation);
          }
        }
      } else if (kind === "bundle" && relation === "patches") {
        const ids = [...new Set(rows.map(row => row.catalog_id))];
        await hydrateBundles(ids);
      } else if (kind === "package" && relation === "patch_packages") {
        const names = [...new Set(rows.map(row => row.name))];
        for (const name of names) if (!relationLoads.has("package:" + name))
          relationLoads.set("package:" + name, loadPatchGraph({package:name}));
        await Promise.all(names.map(name => relationLoads.get("package:" + name)));
      }
      const related = [...new Set(rows.flatMap(row => row[relation] ?? []))];
      // A prior condition can load the relation without needing its derived image fields.
      if (rows[0].__archived && related[0]?.__kind === "bundle")
        await catalog.hydrateBundleImages(related, null, value);
      if (isAggregate) {
        for (const args of Object.values(value ?? {})) {
          const {filter, ...operation} = args ?? {};
          const candidates = narrowed(related, filter);
          await hydrateRelations(candidates, filter);
          // A filter may itself read patch_count. The aggregate operand only
          // consumes rows that survive the filter, independently for each op.
          if (usesPatchCount(operation))
            await checkCounts(filter ? candidates.filter(row => matches(row, filter)) : candidates);
        }
      } else await hydrateRelations(related, value);
    }
  }
  async function prepared(rows, args) {
    rows = narrowed(rows, args.where);
    await hydrateRelations(rows, args.where);
    await hydrateRelations(rows, args.order_by);
    if (args.distinct_on?.includes("patch_count")) await checkCounts(rows);
    return rows;
  }
  async function selected(rows, args, pages) {
    if (args.limit === 0) return [];
    // Each alias must finish its own relationship reads, even for empty order
    // elements. Only share the synchronous filter and sort of a prepared page.
    const ready = await prepared(rows, args);
    if (!pages) return selectRows(ready, args).data;
    const key = bundlePageKey(args);
    if (!pages.has(key)) pages.set(key, selectRows(ready, args).data);
    return pages.get(key);
  }
  async function rowsFor(kind, args, window = false) {
    const where = args.where ?? {};
    if (kind === "patch") return loadPatches(args);
    if (kind === "patch_package") {
      await ensureGraph();
      const packageId = positive(where, ["package_fk"]) ?? positive(where, ["package", "id"]);
      let match;
      if (packageId != null) {
        if (catalog.scan) {
          const [row] = await catalog.scan("package", {id: {_eq: packageId}});
          if (row) match = packageRow(row);
        } else {
          await packages();
          match = tables.package.find(row => row.id === packageId);
        }
        if (!match) return [];
      }
      const pkg = positive(where, ["package", "name"]) ?? match?.name;
      const patchId = positive(where, ["patch_fk"]);
      const patches = await loadPatches({ ...args,
        where: patchId != null ? {_and:[where, {id:{_eq:patchId}}]} : where }, undefined, pkg);
      return patches.flatMap(patch => patch.patch_packages);
    }
    if (kind === "package") {
      // Keep the result set local to this alias, even when other roots need links.
      let rows;
      if (catalog.scan) {
        const ids = mandatoryIn(where, ["id"]);
        const name = positive(where, ["name"]);
        const version = positive(where, ["version"]);
        const scope = {};
        if (ids?.length === 0) return [];
        if (ids && ids.length <= 80) scope.id = {_in: ids};
        if (name != null) scope.name = {_eq: name};
        if (version != null) scope.version = {_eq: version};
        if (Object.keys(scope).length) rows = (await catalog.scan("package", scope)).map(packageRow);
      }
      if (!rows) {
        await packages();
        rows = tables.package;
      }
      const id = positive(where, ["id"]);
      if (id != null && !rows.some(row => row.id === id)) return [];
      if (containsKey(where, "patch_packages") || containsKey(where, "patch_packages_aggregate") ||
          containsKey(args.order_by, "patch_packages_aggregate")) {
        const name = positive(where, ["name"]) ?? rows.find(p => p.id === id)?.name;
        await loadPatches(args, undefined, name, "package");
        if (verifyPackageLinks) return rows.filter(row => row.patch_packages.length);
      } else if (verifyPackageLinks) return verifiedPackages(args, window);
      return rows;
    }
    if (kind === "refresh_jobs") {
      return tables.refresh_jobs ??= (async () => {
        const recorded = catalog.manifest.files["refresh-jobs.json"] ?
          await catalog.file("refresh-jobs.json") : [];
        let live = [];
        try { live = catalog.liveJobs ? await catalog.liveJobs() : []; }
        catch (error) { if (!recorded.length) throw error; }
        return mergeJobs(recorded, live).map(row => graphRow(kind, row));
      })();
    }
    await ensureGraph();
    if (kind === "source_metadata") {
      const id = positive(where, ["id"]);
      if (id != null && !tables.source_metadata.some(row => row.id === id)) return [];
    }
    if (containsKey(where, "patches") || containsKey(where, "patches_aggregate") ||
        containsKey(args.order_by, "patches_aggregate")) {
      await loadPatches(args, undefined, undefined, kind);
    }
    return tables[kind];
  }
  const rootValues = {};
  const bundlePages = new Map();
  let bundleLookups;
  const streamState = { cursor: { ...(options.cursor ?? {}) }, empty: true };
  let cursorStream = false;
  for (const kind of Object.keys(definitions)) {
    // Keep the same async path for every inventory root. An extra promise around
    // a cached selection can change which concurrent error GraphQL reports.
    rootValues[kind] = async args => {
      if (kind === "bundle") catalog.chargeBundleDateWindow?.(args);
      return selected(await rowsFor(kind, args, true), args, kind === "bundle" ? bundlePages : null);
    };
    rootValues[kind + "_aggregate"] = async args =>
      aggregate(await prepared(await rowsFor(kind, args, args.limit != null), args), args,
        kind === "bundle" ? checkAggregate : null);
    rootValues[kind + "_by_pk"] = async args => {
      const where = kind === "patch_package" ?
        { package_fk: { _eq: args.package_fk }, patch_fk: { _eq: args.patch_fk } } :
        { id: { _eq: args.id } };
      const rows = await rowsFor(kind, { where });
      // The inventory is complete here. Cache the first match, including misses,
      // without building another index over every bundle for a single lookup.
      if (kind === "bundle" && bundleLookups?.has(args.id)) return bundleLookups.get(args.id);
      const match = rows.find(row => matches(row, where)) ?? null;
      if (kind === "bundle") (bundleLookups ??= new Map()).set(args.id, match);
      return match;
    };
  }
  let pendingBundleFilters;
  const parentReads = [];
  function trackBundleParents(resolve) {
    if (!useD1Inventory || !bundleParents.size) return resolve;
    return (source, args, context, info) => {
      const result = resolve(source, args, context, info);
      if (info.fieldNodes.some(node => bundleParents.has(node))) parentReads.push(result);
      return result;
    };
  }
  const sourcePatchLoads = new Map();
  const sourcePlans = new Map();
  const sourceRead = Symbol("source siblings");
  function sourcePlan(source) {
    if (!sourcePlans.has(source)) sourcePlans.set(source, {
      planned:new Map(), windows:new Map(), counts:new Map(), nested:new Map(), matches:new Map(),
      linkedChildren:new Map()
    });
    return sourcePlans.get(source);
  }
  function possiblePatchIds(where) {
    // Undefined means unbounded. Negation cannot narrow an upper bound, and
    // an OR needs a finite set for every branch. All terms here test one patch.
    if (!where) return;
    let ids;
    function constrain(values) {
      if (!values) return;
      if (!ids) ids = values;
      else for (const id of ids) if (!values.has(id)) ids.delete(id);
    }
    if (where.id?._eq != null) ids = new Set([where.id._eq]);
    if (where.id?._in) constrain(new Set(where.id._in));
    for (const term of where._and ?? []) constrain(possiblePatchIds(term));
    if (where._or) {
      const union = new Set();
      for (const term of where._or) {
        const branch = possiblePatchIds(term);
        if (!branch) return ids;
        for (const id of branch) union.add(id);
      }
      constrain(union);
    }
    return ids;
  }
  function matchingPatchIds(predicate, ids) {
    // Only ID predicates reach here. Test the full condition because ranges
    // and negation can exclude members of the same candidate set. Avoid a
    // quadratic membership scan beyond the scoped lookup's binding budget.
    if (!ids || ids.size > 95) return;
    try {
      const selected = [...ids].filter(id => matches({id}, predicate));
      return selected.sort((a, b) => a - b);
    } catch (error) {
      // A deeply nested filter may never reach its resolver.
      if (error instanceof CatalogError) return;
      throw error;
    }
  }
  function planBundleChildren(source, nodes, parentArgs, predicate, ancestors = null) {
    const speculative = ancestors !== null;
    if (parentArgs.limit === 0) return;
    let pageArgs;
    try {
      pageArgs = pagination(parentArgs);
    } catch (error) {
      // Only a reached resolver can report a bad page at the correct field path.
      if (error instanceof CatalogError) return;
      throw error;
    }
    const {ids, selected} = predicate ?? {};
    // Each unique patch belongs to one bundle. Offset applies after filtering.
    const candidates = Math.min(source.bundles.length, selected?.length ?? ids?.size ?? Infinity);
    // Aggregate nodes use the same page as bundles, even when statistics cover all matches.
    const window = Math.min(pageArgs.limit, candidates - pageArgs.offset);
    if (window <= 0) return;
    const {planned, windows, nested, linkedChildren} = sourcePlan(source);
    // The selected IDs are not known yet. Use the same representative bundle
    // for every alias, then bound distinct reads by the parent window.
    const bundle = source.bundles[0];
    const page = bundlePageKey({...parentArgs, limit:window, where:predicate?.key ?? parentArgs.where});
    const keys = new Set();
    const directKeys = new Set();
    const children = new Map();
    const wholeKey = catalog.patchReadKey({bundle_ids:[bundle.catalog_id]});
    // A fragment can reach the same page through several different parents.
    const path = needsPackageLinks ? queryKey(ancestors) : null;
    for (const node of nodes) {
      if (!planned.has(node)) planned.set(node, new Set());
      if (planned.get(node).has(path)) continue;
      planned.get(node).add(path);
      for (const [child, direct] of bundleChildren.get(node) ?? [])
        children.set(child, direct || children.get(child));
    }
    for (const [child, direct] of children) {
      const bundles = ["bundles", "bundles_aggregate"].includes(child.name.value);
      const field = schema.getType(bundles ? "source" : "bundle").getFields()[child.name.value];
      let args;
      try {
        args = getArgumentValues(field, child, variables.coerced);
      } catch (error) {
        // Invalid arguments never reach the resolver. Only execute() knows
        // whether the parent returned a bundle and the error should surface.
        if (error instanceof GraphQLError) continue;
        throw error;
      }
      if (bundles) {
        const filter = bundlePredicate(args);
        if (filter) nested.set(filter.key, filter.where);
        else if (needsPatchRows(args)) keys.add(sourceRead);
        const parents = ancestors ?? [];
        planBundleChildren(source, [child], args, filter, needsPackageLinks && predicate ?
          [...parents, {key:predicate.key, offset:pageArgs.offset}] : parents);
        continue;
      }
      // Description matching spends regex budget. Keep those predicates symbolic
      // until a selected bundle actually reaches loadPatches().
      const descriptions = mandatoryBundleDescriptions(args.where);
      const scope = patchBundleScope(args, bundle, undefined, true);
      const {filter, siblings, acrossSource} = patchReadPlan(args, scope);
      const key = catalog.patchReadKey(filter);
      if (needsPackageLinks && predicate) {
        // Child filters do not change the parent window. Only use the direct
        // sibling lookup for whole reads: filtered children can still fit when
        // the selected bundle overflows the bounded page prefetch.
        const whole = !descriptions.length && key === wholeKey;
        const paths = linkedChildren.get(page)?.paths ?? new Map();
        paths.set(path, ancestors ?? []);
        linkedChildren.set(page, {key:predicate.key, args:parentArgs, pageArgs, paths,
          exact:whole && selected?.length === 1 ? selected[0] : null});
      }
      const reads = direct ? directKeys : keys;
      reads.add(descriptions.length ? queryKey([key, descriptions]) : key);
      if (siblings) keys.add(acrossSource && source.bundles.length > 1 ? sourceRead :
        catalog.patchReadKey({bundle_ids:filter.bundle_ids}));
    }
    if (!keys.size && !directKeys.size) return;
    // Aliases of the same bundle page reach the same child reads even when
    // they come through different roots or through aggregate nodes.
    if (!windows.has(page)) windows.set(page, {window, ids:selected ?? ids, offset:pageArgs.offset,
      keys:new Set(), direct:new Set()});
    const entry = windows.get(page);
    // Only a direct resolver registers coverage before filtered siblings resume.
    // A speculative nested page can cover its own children, not other aliases.
    for (const key of keys) entry.keys.add(key);
    const direct = speculative ? directKeys : entry.direct;
    if (!speculative) for (const key of directKeys) direct.add(key);
    if (!needsPackageLinks && direct.has(wholeKey)) {
      direct.clear();
      direct.add(wholeKey);
    }
    if (speculative) for (const key of direct) entry.keys.add(key);
  }
  function countBundleReads(source) {
    const {windows, counts} = sourcePlan(source);
    counts.clear();
    for (const {window, ids, offset, keys, direct} of windows.values()) {
      let reads = window;
      if (ids && patchOwners.size) {
        // A filtered load proves ownership, but only a whole relation covers
        // child reads. Unknown IDs can each belong to a different bundle.
        const owners = new Set();
        let unknown = 0;
        for (const id of ids) {
          const owner = patchOwners.get(id);
          if (!owner) unknown++;
          else if (owner.source === source) owners.add(owner);
        }
        let uncovered = unknown;
        for (const owner of owners) if (!relationLoads.has("bundle:" + owner.catalog_id)) uncovered++;
        // The offset may skip covered owners. Apply it to the full bound,
        // not to the number of owners that still need SQL.
        reads = Math.min(window, uncovered, Math.max(0, unknown + owners.size - offset));
      }
      for (const key of new Set([...keys, ...direct])) {
        if (key === sourceRead) counts.set(key, 1);
        else if (reads) counts.set(key, Math.min(source.bundles.length, (counts.get(key) ?? 0) + reads));
      }
    }
    return counts;
  }
  function sourcePatches(source) {
    if (!sourcePatchLoads.has(source)) {
      const ids = source.bundles.map(bundle => bundle.catalog_id);
      const pending = hydrateBundles(ids).then(() => source.bundles.flatMap(bundle => bundle.patches));
      sourcePatchLoads.set(source, pending);
    }
    return sourcePatchLoads.get(source);
  }
  async function sourceBundleRows(source, where) {
    const url = positive(where, ["source", "url"]);
    if (url != null && url !== source.url) return [];
    const rows = narrowed(source.bundles, where);
    // Register complete reads before sibling ID lookups dispatch. Subsets
    // resume in prepared() after siblings have registered their bundle loads.
    if (rows.length === source.bundles.length) await sourcePatches(source);
    return rows;
  }
  async function linkedBundlePage(pending, filters) {
    const scopes = [];
    for (const source of pending.keys()) {
      const plan = sourcePlan(source);
      const children = [...plan.linkedChildren.values()];
      if (children.length !== plan.windows.size ||
          !children.every(child => filters.has(child.key))) return;
      const {args, exact, key} = children[0] ?? {};
      if (pending.size === 1 && exact != null && filters.size === 1 && plan.counts.size === 1) {
        const {rows} = await readPatchRows({all:true, include_unverified:true, bundle_rows:bundleRows,
          sibling_of:{patch:exact, source:source.id}});
        const ids = new Set(rows.length ? [bundleMap.get(rows[0].bundle_id).id] : []);
        return {rows, matches:new Map([[key, ids]])};
      }
      // Sort each source with the resolver's comparator before SQL pagination.
      // Distinct and relationship ordering need the actual matches first.
      if (children.length && (!sortKeys(args.order_by).every(({path}) => path.length === 1) ||
          children.some(child => child.args.distinct_on?.length || queryKey(child.args.order_by) !== queryKey(args.order_by)))) return;
      const limit = source.bundles.length;
      const ordered = children.length ? selectRows(source.bundles, {order_by:args.order_by, limit}, limit).data : source.bundles;
      const windows = children.map(child => ({key:child.key, ...child.pageArgs, paths:child.paths}));
      scopes.push({ids:ordered.map(row => row.id), windows});
    }
    if (scopes.some(scope => scope.windows.length)) return catalog.sourceBundlePage(filters, scopes, scheduleRead);
  }
  function matchingBundleIds(source, {key, where}) {
    const cached = sourcePlan(source).matches.get(key);
    if (cached) return cached;
    // Collect both axes of the relationship before dispatch: many sources can
    // share a predicate, and one source can have many differently filtered aliases.
    if (!pendingBundleFilters) {
      const pending = new Map();
      const result = Promise.resolve().then(async () => {
        // GraphQL expands each resolved parent into its reachable children.
        // Drain those paths before dispatch, never waiting on a bundles field
        // itself or starting a resolver for an empty parent. GraphQL owns errors.
        while (parentReads.length) await Promise.allSettled(parentReads.splice(0));
        pendingBundleFilters = undefined;
        // Siblings needing complete patches already populate the shared graph.
        const filters = new Map();
        const multiSource = pending.size > 1;
        for (const [source, predicates] of pending) {
          // Package batches depend on the actual patches. When a child already
          // needs this entire source, let sourcePatches serve both levels rather
          // than spend a statement on IDs before we know the package count.
          const counts = countBundleReads(source);
          // For multiple sources even a one-bundle page can share the same
          // statement with its peers instead of spending one read per source.
          const share = needsPackageLinks && (counts.has(sourceRead) || (!multiSource && source.bundles.length === 1 &&
            counts.has(catalog.patchReadKey({bundle_ids:[source.bundles[0].catalog_id]}))));
          if (share || sourcePatchLoads.has(source) || source.bundles.every(bundle =>
            relationLoads.has("bundle:" + bundle.catalog_id))) pending.delete(source);
          else for (const [key, where] of predicates) filters.set(key, where);
        }
        if (!pending.size) return new Map();
        // A later bundle.source resolver sees the same inventory. Include its
        // predicates in this lookup, but only reuse flags within this scope.
        const nested = new Map();
        for (const source of pending.keys()) {
          const plan = sourcePlan(source);
          for (const [key, where] of plan.nested)
            if (!plan.matches.has(key) && !filters.has(key)) nested.set(key, where);
        }
        function rememberPage({rows, matches}) {
          const groups = new Map();
          for (const row of rows) {
            if (!groups.has(row.bundle_id)) groups.set(row.bundle_id, []);
            groups.get(row.bundle_id).push(row);
          }
          for (const [id, rows] of groups)
            prefetchedBundles.set(catalog.patchReadKey({bundle_ids:[id]}), rows);
          return matches;
        }
        async function linkedFallback(predicates) {
          // Distinct and relationship ordering need the actual
          // matches. Keep raw bodies only for predicates with reachable children.
          // The resolver still selects its own page before joining any packages.
          const scopes = [...pending.keys()].map(source => {
            const windows = new Map();
            for (const {key, paths} of sourcePlan(source).linkedChildren.values()) {
              if (!predicates.has(key)) continue;
              if (!windows.has(key)) windows.set(key, {key, offset:0, limit:source.bundles.length, paths:new Map()});
              for (const [path, parents] of paths) windows.get(key).paths.set(path, parents);
            }
            return {ids:source.bundles.map(bundle => bundle.id), windows:[...windows.values()]};
          });
          if (!scopes.some(scope => scope.windows.length)) return;
          const page = await catalog.sourceBundlePage(predicates, scopes, scheduleRead);
          if (page) return rememberPage(page);
        }
        // An uncompiled predicate uses the same source read as its siblings.
        // Reserve it once per affected source, without executing any children.
        function childReads(fallback) {
          let reads = 0;
          for (const [source, predicates] of pending) {
            const plan = sourcePlan(source);
            for (const count of plan.counts.values()) reads += count;
            if (!plan.counts.has(sourceRead) && fallback.some(key => predicates.has(key) ||
                (plan.nested.has(key) && !plan.matches.has(key)))) reads++;
          }
          return reads;
        }
        const page = needsPackageLinks && !nested.size && await linkedBundlePage(pending, filters);
        const matches = page ? rememberPage(page) : await catalog.sourceBundleKeys(filters, pending, childReads,
          nested, scheduleRead, needsPackageLinks ? linkedFallback : undefined);
        for (const [source, predicates] of pending) {
          const plan = sourcePlan(source);
          for (const [key, ids] of matches)
            if (predicates.has(key) || plan.nested.has(key)) plan.matches.set(key, ids);
        }
        return matches;
      });
      pendingBundleFilters = {pending, result};
    }
    const {pending, result} = pendingBundleFilters;
    if (!pending.has(source)) pending.set(source, new Map());
    pending.get(source).set(key, where);
    return result.then(async keys => {
      if (pending.has(source) && keys.has(key)) return keys.get(key);
      // Evaluate only the loaded patches, not every empty bundle per alias.
      const rows = await sourcePatches(source);
      return new Set(rows.filter(row => matches(row, where)).map(row => row.bundle_fk));
    });
  }
  function onlyPatchIds(where) {
    return Object.entries(where ?? {}).every(([key, value]) => value == null || key === "id" ||
      (key === "_not" && onlyPatchIds(value)) ||
      ((key === "_and" || key === "_or") && value.every(onlyPatchIds)));
  }
  function singlePatchFilter(where) {
    // A single-child conjunction or disjunction preserves the same EXISTS.
    // Separate patch predicates can match different patches in the same bundle.
    if (!where || Object.keys(where).length !== 1) return;
    const parts = where._and ?? where._or;
    if (parts?.length === 1) return singlePatchFilter(parts[0]);
    if (where.patches && onlyPatchIds(where.patches)) return where.patches;
  }
  function bundlePredicate(args) {
    if (containsKey(args.order_by, "patches_aggregate")) return;
    const where = singlePatchFilter(args.where);
    if (!where) return;
    const ids = possiblePatchIds(where);
    const selected = matchingPatchIds(where, ids);
    // Compile the same full matching set used by the key. Otherwise the last
    // equivalent alias can replace an indexed lookup with an unsupported IN.
    let filter = where;
    if (selected) {
      if (selected.length === 1) filter = {id:{_eq:selected[0]}};
      else if (selected.length <= 80) filter = {id:{_in:selected}};
      else filter = {_or:[{id:{_in:selected.slice(0,80)}}, {id:{_in:selected.slice(80)}}]};
    }
    return {where:filter, ids, selected, key:queryKey(selected ?? where)};
  }
  function needsPatchRows(args) {
    return containsKey(args.where, "patches") || containsKey(args.where, "patches_aggregate") ||
      containsKey(args.order_by, "patches_aggregate");
  }
  function patchOptions(args) {
    // Empty orders default to ascending ID. Patch IDs are unique and never null.
    const order = sortKeys(args.order_by);
    const simpleOrder = order.every(({path}) => path.length === 1 && path[0] === "id");
    const reverse = order[0]?.direction.startsWith("desc") ?? false;
    const plan = catalog.graphPatchPlan?.(simpleOrder ? {...args, order_by:{id:reverse ? "desc" : "asc"}} : args);
    return {simpleOrder, reverse, plan};
  }
  async function patchPage(plan) {
    const rows = await plan.page();
    // A SQL relationship predicate does not mean the caller wants the graph.
    // Hydrate the page once, only if a node actually selects a relationship.
    let joined;
    const graph = () => joined ??= ensureGraph().then(() =>
      joinPatches(rows.map(row => ({...row, id:row.catalog_id, legacy_id:row.id}))));
    return rows.map((row, i) => ({...row,
      compatiblePackages: () => catalog.patchCompatibility(row, chargeShards),
      bundle: async () => (await graph())[i].bundle,
      patch_packages: async () => (await graph())[i].patch_packages
    }));
  }
  function chargePatchRows(count) {
    scannedPatchRows += count;
    if (scannedPatchRows > patchRowBudget) throw new CatalogError("Query exceeds database budget",422);
  }
  const defaultPatchRoot = rootValues.patch;
  const textWindows = new Map();
  rootValues.patch = args => {
    // Share the bounded result across aliases, not each intermediate keyset page.
    if (!args.q) return patchWindow(args);
    const key = catalog.patchReadKey?.(args) ?? queryKey(args);
    if (!textWindows.has(key)) textWindows.set(key, patchWindow(args));
    return textWindows.get(key);
  };
  async function verifiedPatchWindow(args, reverse, index, ids, all = false) {
    if (ids?.length === 0) return [];
    const {limit, offset} = all ? {limit: Infinity, offset: 0} : pagination(args);
    const scope = indexedPages(index, ids);
    let pages = scope ? index.pages.filter(page => scope.has(page)) : index.pages;
    if (args.package_name && (index.packages || index.packageBundles)) {
      const postings = new Set(packagePages(index, args.package_name));
      pages = pages.filter(page => postings.has(page));
    }
    if (all) checkPatchShardCount(pages.length);
    if (pages.length) await ensureGraph();
    const idOnly = onlyPatchIds(args.where);
    const found = [];
    for (const page of reverse ? pages.slice().reverse() : pages) {
      let rows = await verifiedShard(page);
      if (args.package_name) rows = rows.filter(row => row.packages.some(pkg => pkg.name === args.package_name));
      if (args.where && idOnly) {
        rows = rows.filter(row => matches({id: row.legacy_id}, args.where));
      } else if (args.where) {
        const batch = await joinPatches(rows, false);
        await prepared(batch, args);
        rows = rows.filter((_, i) => matches(batch[i], args.where));
      }
      found.push(...(reverse ? rows.slice().reverse() : rows));
      if (found.length >= offset + limit) break;
    }
    return joinPatches(found.slice(offset, offset + limit));
  }
  async function patchWindow(args) {
    const {simpleOrder, reverse, plan} = patchOptions(args);
    if (plan) return patchPage(plan);
    const nameList = mandatoryIn(args.where ?? {}, ["name"]);
    if (!catalog.rows && !args.q && !args.package_name && !args.bundle_id && !args.patch_ids &&
        !args.distinct_on?.length && simpleOrder && Array.isArray(nameList) &&
        nameList.every(name => typeof name === "string") &&
        catalog.manifest.files["patch-name-ids.json"]) {
      if (args.limit === 0) return [];
      const {limit,offset} = pagination(args);
      const index = await catalog.file("patch-name-ids.json");
      const ids = [...new Set(nameList.flatMap(name =>
        Object.hasOwn(index,name) ? index[name] : []))].sort((a,b)=>a-b);
      if (!ids.length) return [];
      if (await needsPatchVisibilityCheck())
        return verifiedPatchWindow(args, reverse, await catalog.patchIndex(), ids);
      const ordered = reverse ? ids.slice().reverse() : ids;
      const exactOnly = Object.keys(args.where).length === 1 &&
        Object.keys(args.where.name ?? {}).length === 1 &&
        (Object.hasOwn(args.where.name, "_eq") || Object.hasOwn(args.where.name, "_in"));
      if (exactOnly) {
        const rows = [];
        const window = ordered.slice(offset,offset+limit);
        for (let i = 0; i < window.length; i += 12)
          rows.push(...await loadPatches({patch_ids:window.slice(i,i+12)}));
        return selected(rows,{...args,offset:0});
      }
      const matched = [];
      for (let i = 0; i < ordered.length && matched.length < offset + limit; i += 12) {
        const batch = await loadPatches({patch_ids:ordered.slice(i,i+12)});
        await prepared(batch,args);
        batch.sort((a,b)=>reverse ? b.id-a.id : a.id-b.id);
        matched.push(...batch.filter(row=>matches(row,args.where)));
      }
      return selected(matched,args);
    }
    const searchRecords = args.q && catalog.rows && !catalog.document?.patchIndexesAligned;
    if (!searchRecords && (args.q || args.package_name) && (!args.where || !Object.keys(args.where).length) &&
        !args.bundle_id && !args.distinct_on?.length &&
        simpleOrder) {
      if (args.limit === 0) return [];
      if (args.package_name && !args.q && await needsPatchVisibilityCheck())
        return verifiedPatchWindow(args, reverse, await catalog.patchIndex());
      await ensureGraph();
      const {limit,offset} = pagination(args);
      if (catalog.rows && !args.q) {
        // D1 applies the exact package filter before paging in numeric ID order.
        const page = await readPatchRows({package:args.package_name, limit, page_cursor:offset,
          reverse, compact:true, include_unverified:true});
        return joinPatches(page.rows);
      }
      const found = [];
      let cursor = 0;
      let skipped = 0;
      if (args.package_name && !args.q && catalog.manifest.files["patch-package-counts.json"]) {
        const counts = (await catalog.file("patch-package-counts.json"))[args.package_name] ?? {};
        const pages = Object.keys(counts).sort();
        if (reverse) pages.reverse();
        for (const page of pages) {
          if (skipped + counts[page] > offset) break;
          skipped += counts[page];
          cursor++;
        }
      }
      // Patch shards are sorted by legacy ID. Walk forward or backward to
      // fetch only the requested window, keeping the same budgets.
      while (found.length < limit + offset - skipped) {
        const page = await readPatchRows({ q:args.q ?? "",
          package:args.package_name, page_cursor:cursor,
          page_count:1, include_unverified:true, bundle_rows:bundleRows,
          reverse_pages:reverse });
        found.push(...page.rows);
        if (page.next_cursor == null) break;
        cursor = page.next_cursor;
      }
      const rows = await joinPatches(found);
      return selected(rows,{...args,offset:offset-skipped});
    }
    if (!catalog.rows && onlyPatchIds(args.where) && !args.q && !args.package_name &&
        !args.bundle_id && !args.distinct_on?.length && simpleOrder) {
      if (args.limit === 0) return [];
      const index = await catalog.patchIndex();
      const verify = await needsPatchVisibilityCheck();
      if (verify && (!index.patch_ids || !Object.keys(args.where ?? {}).length))
        return verifiedPatchWindow(args, reverse, index);
      if (index.patch_ids) {
        const {limit,offset} = pagination(args);
        const required = mandatoryIn(args.where, ["id"]);
        const candidates = required ? [...new Set(required)].filter(id => Object.hasOwn(index.patch_ids, id)) :
          Object.keys(index.patch_ids).map(Number);
        const ids = candidates.filter(id => matches({id},args.where ?? {})).sort((a,b)=>a-b);
        if (verify) return verifiedPatchWindow(args, reverse, index, ids);
        if (reverse) ids.reverse();
        const rows = await loadPatches({patch_ids:ids.slice(offset,offset+limit)});
        return selected(rows,{...args,offset:0});
      }
    }
    if (catalog.rows && (searchRecords || !args.q && !args.package_name && !args.bundle_id) &&
        !args.patch_ids && !args.distinct_on?.length &&
        simpleOrder && !containsKey(args.where, "patches") &&
        !containsKey(args.where, "patches_aggregate")) {
      if (args.limit === 0) return [];
      await ensureGraph();
      const {limit,offset} = pagination(args);
      const where = args.where ?? {};
      const scope = patchBundleScope(args);
      if (scope.bundle_ids?.length === 0 || scope.bundle_fks?.length === 0) return [];
      const idBound = op => {
        const bounds = [];
        function collect(cond) {
          if (!cond || typeof cond !== "object") return;
          if (Number.isFinite(cond.id?.[op])) bounds.push(cond.id[op]);
          for (const nested of cond._and ?? []) collect(nested);
          if (Array.isArray(cond._or) && cond._or.length === 1) collect(cond._or[0]);
        }
        collect(where);
        if (!bounds.length) return undefined;
        return op === "_gt" ? Math.max(...bounds) : Math.min(...bounds);
      };
      const matched = [];
      let skipped = 0;
      const pkg = args.package_name ?? indexedPackage(where);
      const patchIds = mandatoryIn(where, ["id"]);
      let minId = idBound("_gt"), maxId = idBound("_lt");
      const hasWhere = Object.keys(where).length > 0;
      // A short first page can cost one extra query for sparse Unicode matches.
      // Only split an isolated search when the entire scan still fits. Other
      // roots and nested lists can need more queries, even for filter-only links.
      const shortWindow = searchRecords && !hasWhere && !args.bundle_id && !pkg &&
        textWindows.size === 1 && !needsPackageLinks && catalog.remainingQueries() > patchRowBudget / fullBatch &&
        fields.every(({node, root, parentType}) => node === root ? node.name.value === "patch" &&
          node.arguments.some(arg => arg.name.value === "q" && valueFromASTUntyped(arg.value, variables.coerced)) :
          !arrays[parentType?.name]?.[node.name.value.replace(/_aggregate$/, "")]);
      let pageSize = shortWindow ?
        Math.min(fullBatch, Math.max(100, offset + limit + 32)) : fullBatch;
      let firstPage = true;
      while (matched.length < limit) {
        const page = await readPatchRows({
          q: args.q, ...scope, package: pkg, patch_ids: patchIds, patch_names: nameList,
          limit: pageSize, compact: true, keyset: true,
          min_id: minId, max_id: maxId, reverse, include_unverified: true
        }, firstPage);
        firstPage = false;
        // Only the returned window belongs in the shared graph. Predicates on
        // reverse relationships still hydrate their full scope through prepared().
        const batch = hasWhere ? await joinPatches(page.rows, false) : page.rows;
        await prepared(batch, args);
        for (const [index, row] of batch.entries()) {
          if (!matches(row, where) || skipped++ < offset) continue;
          matched.push(page.rows[index]);
          if (matched.length === limit) break;
        }
        if (page.next_cursor == null || matched.length === limit) break;
        // A short first page must not push the last batch past the scan budget.
        pageSize = Math.min(fullBatch, patchRowBudget - scannedPatchRows);
        if (pageSize <= 0) throw new CatalogError("Query exceeds database budget",422);
        if (reverse) maxId = page.next_cursor;
        else minId = page.next_cursor;
      }
      return joinPatches(matched);
    }
    return defaultPatchRoot(args);
  }
  const fallbackPatchAggregate = rootValues.patch_aggregate;
  const patchStatistics = new Map();
  const filteredPatchStatistics = new Map();
  rootValues.patch_aggregate = async args => {
    // Only an explicit limit bounds both nodes and statistics. The default
    // node page must not truncate the count when the limit is omitted.
    if (args.limit != null) {
      const rows = args.limit === 0 ? [] : await rootValues.patch(args);
      return { aggregate: aggregate(rows).aggregate, nodes: () => rows };
    }
    const {plan} = patchOptions(args);
    if (!plan) return indexedPatchAggregate(args, fallbackPatchAggregate);
    const key = queryKey(args);
    // Index eligibility depends on the original arguments. Share only the SQL
    // fallback before a second reservation can change its LIMIT and offset cost.
    const filtered = () => {
      const window = plan.statRowsKey();
      if (!filteredPatchStatistics.has(window))
        filteredPatchStatistics.set(window, plan.statRows(scheduleRead).then(rows => aggregate(rows)));
      return filteredPatchStatistics.get(window);
    };
    const statistic = async op => {
      if (!patchStatistics.has(key)) patchStatistics.set(key, indexedPatchAggregate(args, filtered, plan));
      const value = (await patchStatistics.get(key)).aggregate[op];
      return typeof value === "function" ? value() : value;
    };
    return {
      aggregate: {count:plan.count, ...Object.fromEntries(["min", "max", ...numericOperations]
        .map(op => [op, () => statistic(op)]))},
      nodes: () => patchPage(plan)
    };
  };
  function visiblePatchStatistics(plan, exactName, fallback) {
    let totals, squares;
    const extrema = new Map();
    const binary = (regexContext.getStore()?.compare ?? defaultComparator).profile === "C";
    const statistic = async (op, field) => {
      if (exactName != null && field !== "id") {
        if (field === "name") return await plan.count() ? exactName : null;
        return (await fallback()).aggregate[op]?.[field] ?? null;
      }
      if (definitions.patch[field] === "String") {
        if (!extrema.has(field)) extrema.set(field, plan.extrema(field, binary, scheduleRead));
        return (await extrema.get(field))[op];
      }
      const summary = await (totals ??= plan.summary());
      const count = summary["count_" + field];
      if (!count) return null;
      if (op === "min" || op === "max" || op === "sum") return summary[op + "_" + field];
      if (op === "avg") return summary["sum_" + field] / count;
      const centered = await (squares ??= plan.summary(summary));
      return varianceStatistic(op, count, centered[field]);
    };
    return Object.fromEntries(["min", "max", ...numericOperations].map(op => [op,
      Object.fromEntries(Object.entries(definitions.patch)
        .filter(([, type]) => type === "Int" || type === "String" && (op === "min" || op === "max"))
        .map(([field]) => [field, () => statistic(op, field)]))]));
  }
  async function indexedPatchAggregate(args, defaultPatchAggregate, plan) {
    const exactName = args.where?.name?._eq;
    const byName = typeof exactName === "string" && Object.keys(args).length === 1 &&
      Object.keys(args.where).length === 1 && Object.keys(args.where.name).length === 1 &&
      catalog.manifest.files["patch-name-ids.json"];
    const unfiltered = !Object.keys(args).length;
    const all = unfiltered && catalog.manifest.files["patch-statistics.json"];
    if ((unfiltered || byName) && await needsPatchVisibilityCheck()) return {
      aggregate: async () => {
        let ids;
        if (byName) {
          const names = await catalog.file("patch-name-ids.json");
          if (!Object.hasOwn(names, exactName) || !names[exactName].length) return aggregate([]).aggregate;
          ids = names[exactName];
        }
        const index = await catalog.patchIndex();
        return aggregate(await verifiedPatchWindow(args, false, index, ids, true)).aggregate;
      },
      nodes: () => rootValues.patch(args)
    };
    // Older publications can have equal counts but different visible rows. Only reuse
    // snapshot statistics when the publisher compared the entire public inventory.
    if (plan && (all || byName) && !catalog.document?.patchIndexesAligned)
      return {aggregate: visiblePatchStatistics(plan, byName ? exactName : null, defaultPatchAggregate)};
    if (byName) {
      const index = await catalog.file("patch-name-ids.json");
      const ids = Object.hasOwn(index,exactName) ? index[exactName] : [];
      let fallback;
      const full = async () => {
        fallback ??= defaultPatchAggregate(args);
        return (await fallback).aggregate;
      };
      let indexedAggregate;
      const indexedId = op => {
        indexedAggregate ??= aggregate(ids.map(id => ({__kind:"patch",id}))).aggregate;
        return indexedAggregate[op].id;
      };
      const operations = Object.fromEntries(["min","max",...numericOperations].map(op =>
        [op, ids.length ? async () => (await full())[op] : () => ({})]));
      for (const op of ["min","max"]) operations[op] = () => ({
        name: ids.length ? exactName : null,
        id: ids.length ? () => indexedId(op) : null,
        ...Object.fromEntries(Object.entries(definitions.patch)
          .filter(([key,type]) => key !== "name" && key !== "id" && type !== "Boolean")
          .map(([key]) => [key, ids.length ?
            async () => (await full())[op]?.[key] ?? null : null]))
      });
      for (const op of numericOperations) operations[op] = () => ({
        id: ids.length ? () => indexedId(op) : null,
        bundle_fk: ids.length ? async () => (await full())[op]?.bundle_fk ?? null : null
      });
      return {aggregate:{
        ...operations,
        count: async ({columns,distinct}={}) => {
          if (!ids.length) return 0;
          if (!columns?.length || columns.every(column =>
            column === "id" || column === "name"))
            return distinct && columns?.length && !columns.includes("id") ? 1 : ids.length;
          return (await full()).count({columns,distinct});
        }
      },nodes:()=>rootValues.patch(args)};
    }
    if (all) {
      const stats = await catalog.file("patch-statistics.json");
      const locale = String(catalog.regexLocale ?? site.postgres_locale ?? "en_US.utf8")
        .toLowerCase().replace(/[-_.]/g,"");
      const profile = ["c","posix","cutf8"].includes(locale) ? "C" : "en_US.utf8";
      const extrema = stats.text_extrema?.[profile];
      const aggregates = {...stats.aggregate};
      for (const op of ["min","max"]) aggregates[op] = extrema ?
        {...aggregates[op],...extrema[op]} :
        async () => (await defaultPatchAggregate({})).aggregate[op];
      return { aggregate: {...aggregates,count:async ({columns,distinct}={})=>{
        if (!columns?.length) return stats.count;
        if (columns.some(column=>!(stats.columns ?? []).includes(column)))
          return (await defaultPatchAggregate({})).aggregate.count({columns,distinct});
        if (columns.length > 1) {
          if (distinct) throw new CatalogError("Narrow the patch filter for multi-column distinct counts",422);
          const required = columns.reduce((mask,key)=>mask | (1 << stats.columns.indexOf(key)),0);
          return Object.entries(stats.null_masks).reduce((total,[mask,count]) =>
            total + ((Number(mask) & required) === 0 ? count : 0),0);
        }
        return (distinct ? stats.distinct : stats.nonnull)[columns[0]] ?? 0;
      }}, nodes:()=>rootValues.patch({}) };
    }
    return defaultPatchAggregate(args);
  }
  rootValues.release = rootValues.bundle;
  rootValues.catalog_generation = () => catalog.manifest.generation;
  rootValues.historical_releases = args => {
    if (!catalog.history) throw new CatalogError("Historical archive requires the D1 backend",503);
    return catalog.history(args);
  };
  rootValues.historical_release = async args =>
    (await rootValues.historical_releases({id:args.id,limit:1})).data[0] ?? null;
  for (const [root,kind] of Object.entries({historical_bundles:"bundle",historical_patches:"patch",
    historical_packages:"package",historical_patch_packages:"patch_package"}))
    rootValues[root] = args => {
      if (!catalog.historicalRows) throw new CatalogError("Historical archive requires the D1 backend",503);
      return catalog.historicalRows(kind,args,{graphRow,prepared,mandatoryIn});
    };
  rootValues.historical_apps = async args => {
    if (!catalog.rows) throw new CatalogError("Historical archive requires the D1 backend",503);
    return (await catalog.rows("app",{...args,include_archived:true,allowZeroLimit:true})).map(({__kind,__archived,...row})=>row);
  };
  rootValues.historical_sources = args => {
    if (!catalog.rows) throw new CatalogError("Historical archive requires the D1 backend",503);
    return catalog.rows("history_source",{...args,allowZeroLimit:true});
  };
  for (const kind of Object.keys(definitions)) {
    rootValues[kind + "_stream"] = async (args, info) => {
      cursorStream = true;
      const key = info.path.key;
      const selection = streamArguments(args, streamState.cursor[key]);
      let batch;
      // Unique numeric patch IDs can use the compact index, avoiding a broad
      // scan while keeping the same shard and response budgets.
      if (kind === "patch" && selection.columns.length === 1 &&
          selection.columns[0].name === "id") {
        const id = selection.where._and[1]._or[0];
        const where = !args.where || !Object.keys(args.where).length ? id : selection.where;
        const data = await rootValues.patch({...selection,where});
        batch = {data,cursor:data.length ? [data.at(-1).id] : null};
      } else {
        const rows = await prepared(await rowsFor(kind,selection),selection);
        batch = streamBatch(rows,selection);
      }
      // WITH TIES may return more rows than batch_size. Charge the full batch
      // before GraphQL expands its nested relationships.
      checkedOperationFields(document, operation, variables.coerced, {[key]:batch.data.length});
      if (batch.cursor) { streamState.cursor[key] = batch.cursor; streamState.empty = false; }
      return batch.data;
    };
  }
  const result = await execute({
    schema, document, rootValue: rootValues, variableValues: variables.coerced,
    operationName: payload.operationName,
    fieldResolver: trackBundleParents(async (source, args, context, info) => {
      if (["query_root","subscription_root"].includes(info.parentType.name))
        return rootValues[info.fieldName]?.(args,info);
      const field = info.fieldName;
      if (info.parentType.name === "historical_release" && field === "document")
        return catalog.historyDocument(source.id,args,source);
      if (source?.__archived && catalog.historicalField) {
        const resolved = await catalog.historicalField(source,args,info,{aggregate,selectRows,graphRow,prepared});
        if (resolved.handled) return resolved.value;
        return source[field];
      }
      if (source?.__kind === "bundle" && field === "patch_count") await checkCounts([source]);
      if (source?.__kind === "bundle" && field === "description") {
        if (useD1Inventory || descriptionsPromise) return source.description;
        const shard = "graphql-descriptions/" + Math.floor(source.id / 400) + ".json";
        if (catalog.manifest.files[shard])
          return (await catalog.file(shard))[source.catalog_id] ?? null;
        if (catalog.manifest.files["graphql-bundle-descriptions.json"])
          return (await catalog.file("graphql-bundle-descriptions.json"))[source.catalog_id] ?? null;
        return (await catalog.file("bundles/" + source.catalog_id + ".json")).description;
      }
      const isAggregate = field.endsWith("_aggregate");
      const relation = isAggregate ? field.slice(0, -10) : field;
      if (arrays[source?.__kind]?.[relation]) {
        let rows;
        if (source.__kind === "bundle") {
          rows = await loadPatches(args, source);
        } else if (source.__kind === "package") {
          await ensureGraph();
          await loadPatches(args, undefined, source.name);
          rows = source.patch_packages;
        } else if (source.__kind === "source") {
          // A child filter can read once per returned bundle. Bound each window
          // before the predicates run, sharing repeated filters on the same bundle.
          const patchFilter = useD1Inventory && bundlePredicate(args);
          if (useD1Inventory) planBundleChildren(source, info.fieldNodes, args, patchFilter);
          if (patchFilter) {
            const keys = await matchingBundleIds(source, patchFilter);
            rows = source.bundles.filter(bundle => keys.has(bundle.id));
            args = {...args, where:undefined};
          } else if (needsPatchRows(args)) {
            if (useD1Inventory) rows = await sourceBundleRows(source, args.where);
            else await loadPatches({where:{_and:[args.where ?? {}, {source_fk:{_eq:source.id}}]}},
                                   undefined, undefined, "bundle");
          }
          rows ??= source.bundles;
        } else rows = typeof source[relation] === "function" ? await source[relation]() : source[relation];
        return isAggregate ? aggregate(await prepared(rows, args), args,
          relation === "bundles" ? checkAggregate : null) : selected(rows, args);
      }
      const value = source?.[field];
      return typeof value === "function" ? value(args) : value;
    })
  });
  return cursorStream ? {...result, extensions:{registryStream:streamState}} : result;
}
