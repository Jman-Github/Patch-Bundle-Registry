import { patchDisplayName } from "./site.js";
import { formatPatchDescription, renderablePatchOptions } from "./details.js";

function keyOf(patch) {
    return patch.name?.trim() || patch.display_name?.trim() || "";
}

function canonical(value) {
    if (Array.isArray(value)) return value.map(canonical);
    if (!value || typeof value !== "object") return value;
    return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical(value[key])]));
}

export function patchCompatibility(patch) {
    const unrestricted = new Set(), restricted = new Map();
    for (const { name, versions } of patch.compatiblePackages || []) {
        if (!versions?.length) {
            unrestricted.add(name);
            continue;
        }
        if (!restricted.has(name)) restricted.set(name, new Set());
        const supported = restricted.get(name);
        for (const version of versions) supported.add(version);
    }
    // A publisher can list both unrestricted and version-specific links for one app.
    const entries = [...unrestricted].map(name => ({ name, versions: [] }));
    for (const [name, versions] of restricted) entries.push({ name, versions: [...versions].sort() });
    return entries.sort((a, b) => a.name.localeCompare(b.name));
}

function optionSignature(option) {
    const { description: rawDescription, ...fields } = option;
    // Older ReVanced checkpoints stored the name without its identical key.
    if (typeof fields.key === "string" && fields.key === fields.name) delete fields.key;
    const description = formatPatchDescription(rawDescription);
    if (description) fields.description = description;
    return JSON.stringify(canonical(fields));
}

export function patchDependencies(patch) {
    if (!Array.isArray(patch.dependencies)) return null;
    const names = patch.dependencies.filter(name => typeof name === "string").map(name => name.trim());
    return [...new Set(names.filter(Boolean))].sort();
}

function fields(patch) {
    return {
        name: patch.display_name?.trim() || patchDisplayName(patch),
        description: formatPatchDescription(patch.description),
        compatibility: JSON.stringify([Boolean(patch.universal), patchCompatibility(patch)]),
        options: JSON.stringify(renderablePatchOptions(patch.options).map(optionSignature).sort()),
        use: typeof patch.use === "boolean" ? patch.use : null,
        dependencies: JSON.stringify(patchDependencies(patch)),
        category: typeof patch.category === "string" ? patch.category.trim() : ""
    };
}

function group(patches) {
    const groups = new Map();
    for (const patch of patches) {
        const key = keyOf(patch);
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(patch);
    }
    return groups;
}

function entry(patch) {
    const displayedFields = fields(patch);
    return { patch, fields: displayedFields, signature: JSON.stringify(displayedFields) };
}

function packageTarget(patch) {
    const names = [...new Set((patch.compatiblePackages || []).map(pkg => pkg.name))].sort();
    return names.length || patch.universal ? JSON.stringify([Boolean(patch.universal), names]) : null;
}

function uniqueTargets(entries) {
    const targets = new Map();
    for (const entry of entries) {
        const target = packageTarget(entry.patch);
        if (target === null) continue;
        targets.set(target, targets.has(target) ? null : entry);
    }
    return targets;
}

export function comparePatchLists(baseline, current) {
    const before = group(baseline), after = group(current);
    const result = { added: [], removed: [], changed: [] };
    for (const key of new Set([...before.keys(), ...after.keys()])) {
        if (!before.has(key) || !after.has(key)) {
            for (const patch of before.get(key) || []) result.removed.push(patch);
            for (const patch of after.get(key) || []) result.added.push(patch);
            continue;
        }
        const previous = before.get(key).map(entry);
        const next = after.get(key).map(entry);
        const unmatched = previous.filter(item => {
            const index = next.findIndex(candidate => item.signature === candidate.signature);
            if (index < 0) return true;
            next.splice(index, 1);
            return false;
        });
        function changed(oldPatch, newPatch) {
            result.changed.push({
                before: oldPatch.patch, after: newPatch.patch,
                fields: Object.keys(oldPatch.fields).filter(field => oldPatch.fields[field] !== newPatch.fields[field])
            });
        }
        if (!unmatched.length && !next.length) continue;
        if (key && unmatched.length === 1 && next.length === 1) {
            if (previous.length === 1 || packageTarget(unmatched[0].patch) === packageTarget(next[0].patch)) {
                changed(unmatched[0], next[0]);
            } else {
                result.removed.push(unmatched[0].patch);
                result.added.push(next[0].patch);
            }
            continue;
        }
        const removed = new Set(unmatched), added = new Set(next);
        if (key && removed.size && added.size) {
            // Within duplicate names, only a unique package target identifies a variant.
            const newTargets = uniqueTargets(next);
            for (const [target, oldPatch] of uniqueTargets(unmatched)) {
                const newPatch = newTargets.get(target);
                if (oldPatch && newPatch) {
                    changed(oldPatch, newPatch);
                    removed.delete(oldPatch);
                    added.delete(newPatch);
                }
            }
        }
        for (const item of removed) result.removed.push(item.patch);
        for (const item of added) result.added.push(item.patch);
    }
    const byName = (a, b) => patchDisplayName(a).localeCompare(patchDisplayName(b));
    result.added.sort(byName);
    result.removed.sort(byName);
    result.changed.sort((a, b) => byName(a.after, b.after));
    return result;
}

// Preserve the original whitespace and bound the work for unusually long descriptions.
export function wordDiff(before, after) {
    const left = before.match(/\S+\s*|\s+/gu) || [];
    const right = after.match(/\S+\s*|\s+/gu) || [];
    let start = 0;
    let leftEnd = left.length, rightEnd = right.length;
    while (start < leftEnd && start < rightEnd && left[start] === right[start]) start++;
    while (leftEnd > start && rightEnd > start && left[leftEnd - 1] === right[rightEnd - 1]) {
        leftEnd--;
        rightEnd--;
    }
    return [
        { kind: "same", text: left.slice(0, start).join("") },
        ...diffTokens(left.slice(start, leftEnd), right.slice(start, rightEnd)),
        { kind: "same", text: left.slice(leftEnd).join("") }
    ].filter(item => item.text);
}

function diffTokens(left, right) {
    if (!left.length || !right.length || left.length * right.length > 40_000)
        return [{ kind: "removed", text: left.join("") }, { kind: "added", text: right.join("") }];
    const scores = Array.from({ length: left.length + 1 }, () => new Uint16Array(right.length + 1));
    for (let i = left.length - 1; i >= 0; i--) {
        for (let j = right.length - 1; j >= 0; j--) {
            scores[i][j] = left[i] === right[j] ? 1 + scores[i + 1][j + 1] :
                Math.max(scores[i + 1][j], scores[i][j + 1]);
        }
    }
    const result = [];
    const append = (kind, text) => {
        const last = result.at(-1);
        if (last?.kind === kind) last.text += text;
        else result.push({ kind, text });
    };
    let i = 0, j = 0;
    while (i < left.length || j < right.length) {
        if (i < left.length && j < right.length && left[i] === right[j]) {
            append("same", left[i++]);
            j++;
        } else if (i < left.length && (j === right.length || scores[i + 1][j] >= scores[i][j + 1])) {
            append("removed", left[i++]);
        } else {
            append("added", right[j++]);
        }
    }
    return result;
}
