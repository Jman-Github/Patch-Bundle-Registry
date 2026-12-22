import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { runInNewContext } from "node:vm";
import { bindSearchInput } from "../../shared/source-picker.js";
import { createBrowsePreferences } from "../../shared/preferences.js";
import { countLabel, latestReleaseIds, matchesReleaseFilter } from "../../shared/site.js";
import { appBundleIds, filterApps } from "../../shared/apps.js";
import { ApiCatalog } from "../../shared/api-catalog.js";
import { readSiteRoute, siteRouteUrl } from "../../shared/site-navigation.js";
import { compareReleaseDates } from "../../shared/catalog.js";

function storage() {
    let value;
    return { getItem: () => value, setItem: (key, next) => { value = next; } };
}
test("Browsing preferences survive reload with independent tab searches and filters", () => {
    const saved = storage(), prefs = createBrowsePreferences(() => saved);
    prefs.save("bundles", {search:"Hide Ads", package:"com.video@19.16", source:"https://github.com/a/b",
        version:"v1", type:"Morphe:V1", release:"all", grid:false});
    prefs.activate("apps");
    prefs.save("apps", {search:"Video App", package:"20.0", type:"ReSeam:v1", release:"latest", grid:true, version:"ignored"});
    prefs.save("changelogs", {type:"ReVanced:V4"});
    const reload = createBrowsePreferences(() => saved);
    assert.equal(reload.activeTab, "apps");
    assert.equal(reload.read("bundles").search, "Hide Ads");
    assert.equal(reload.read("bundles").version, "v1");
    assert.equal(reload.read("apps").search, "Video App");
    assert.equal(reload.read("apps").type, "Reseam");
    assert.equal(reload.read("changelogs").type, "ReVanced:v22");
    prefs.save("changelogs", {type:"ReVanced:V3"});
    assert.equal(prefs.read("changelogs").type, "ReVanced:v21");
    assert.equal(reload.read("apps").version, "");
    assert.equal(reload.read("apps").release, "latest");
    reload.read("bundles").search = "mutated";
    assert.equal(reload.read("bundles").search, "Hide Ads");
});
test("Changelog days start closed and remember their open state across reloads", () => {
    const saved = storage(), prefs = createBrowsePreferences(() => saved);
    assert.equal(prefs.isChangelogDayOpen("2026-11-22"), false);
    prefs.setChangelogDayOpen("2026-11-22", true);
    prefs.setChangelogDayOpen("2026-11-23", true);
    prefs.save("changelogs", { search: "morphe" });
    const reload = createBrowsePreferences(() => saved);
    assert.equal(reload.isChangelogDayOpen("2026-11-22"), true);
    assert.equal(reload.isChangelogDayOpen("2026-11-23"), true);
    reload.setChangelogDayOpen("2026-11-22", false);
    const reopened = createBrowsePreferences(() => saved);
    assert.equal(reopened.isChangelogDayOpen("2026-11-22"), false);
    assert.equal(reopened.isChangelogDayOpen("2026-11-23"), true);
});

test("Calendar view is opt-in and persists separately from the bundle layout", () => {
    const saved = storage(), prefs = createBrowsePreferences(() => saved);
    assert.equal(prefs.changelogCalendar, false);
    prefs.setChangelogCalendar(true);
    prefs.save("bundles", { grid: false });
    const reload = createBrowsePreferences(() => saved);
    assert.equal(reload.changelogCalendar, true);
    assert.equal(reload.read("bundles").grid, false);
});

test("Malformed or blocked storage preserves usable defaults and in-memory tab state", () => {
    for (const getStorage of [() => ({getItem: () => "{"}),
        () => { throw new Error("Blocked"); },
        () => ({getItem: () => null, setItem: () => { throw new Error("Full"); }})]) {
        const prefs = createBrowsePreferences(getStorage, false);
        assert.equal(prefs.read("apps").grid, false);
        prefs.save("bundles", {search:"ads", release:"invalid"});
        prefs.activate("apps");
        assert.equal(prefs.read("bundles").search, "ads");
        assert.equal(prefs.read("bundles").release, "latest");
    }
});
test("Count labels use singular for one and plural for zero or many", () => {
    for (const [noun, plural] of [["bundle","bundles"], ["app group","app groups"],
        ["source","sources"], ["patch","patches"]]) {
        assert.equal(countLabel(0, noun, plural), "0 " + plural);
        assert.equal(countLabel(1, noun, plural), "1 " + noun);
        assert.equal(countLabel(2, noun, plural), "2 " + plural);
    }
});
function node(id = "") {
    const classes = new Set();
    return {id, value:"", options:[], dataset:{}, handlers:{},
        classList:{contains: x => classes.has(x), toggle(x, enabled) {
            if (enabled) classes.add(x); else classes.delete(x);
        }},
        setAttribute(){}, replaceChildren(...options) { this.options = options; },
        addEventListener(event, fn) { this.handlers[event] = fn; },
        click() { this.handlers.click(); }, focus() {}
    };
}
async function frontend(prefs, suppliedSummaries) {
    const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
    const tabs = [node("bundles-tab"),node("apps-tab"),node("changelogs-tab")], fields = {};
    const url = "https://github.com/a/b";
    const summaries = suppliedSummaries || [
        {id:"new", version:"v2", source:{url}, bundle_type:"Morphe:V1", is_latest:true},
        {id:"old", version:"v1", source:{url}, bundle_type:"Morphe:V1", is_latest:false}
    ];
    const transformBundle = b => ({...b, sourceUrl:b.source.url,
        bundleType:b.bundle_type, isLatest:b.is_latest, isPrerelease:Boolean(b.is_prerelease)});
    const context = {document:{querySelectorAll:()=>tabs,querySelector:()=>node(),
        getElementById:id=>fields[id]??=node(id)},results:node(),container:node(),viewToggle:node(),
        input:node(),packageFilter:node(),sourceFilter:node(),bundleVersionFilter:node(),bundleTypeFilter:node(),status:node(),historyWarning:node(),historyRetry:node(),
        track:node(),releaseFeed:node(),calendarToggle:node(),versionPicker:{sync(){}},typePicker:{sync(){}},
        filterButtons:["all","latest","release","prerelease"].map(filter=>Object.assign(node(),{dataset:{filter}})),
        navigationReady:true,navigationRevision:0,navigation:{read:()=>null,write(){return true;}},
        detailsBrowser:{close(){},openApp(){},async openBundle(){}},
        searchSequence:0,searchRetry:node(),resetFilters:node(),
        virtualizer:null, repaintChangelogs:undefined, displayedChangelogFilters:undefined, filterApps,
        sourceSelection:0,sourcePicker:{sync(){}}, browsePreferences:prefs,currentTab:prefs.activeTab,currentSourceUrl:"",
        summaries,currentLatestIds:latestReleaseIds(summaries),latestBundles:[transformBundle(summaries[0])],sourceVersions:[],allBundles:[],catalog:{},
        transformBundle,compareReleaseDates,matchesReleaseFilter,bundleTypeLabel:x=>x,
        Option: function(label,value) { this.label=label; this.value=value; },
        populateSourceOptions(){},clearVirtualizer(){},renderFilteredBundles(options={}){context.saveBrowsePreferences({updateUrl:options.updateUrl !== false,userAction:options.userAction === true});}};
    runInNewContext(source.slice(source.indexOf("async function selectSource("),
        source.indexOf("\nfunction transformPatch(")), context);
    // Exercise the production selection/reconciliation functions, not a parallel implementation.
    runInNewContext(source.slice(source.indexOf("function reconcileSourceSelection("),
        source.indexOf("\nfunction installAvatarFallback(")), context);
    runInNewContext(source.slice(source.indexOf("function eligibleAppBundles("),
        source.indexOf("\nfunction renderFilteredApps(")), context);
    runInNewContext(source.slice(source.indexOf("function saveBrowsePreferences("),
        source.indexOf("\nvoid loadBundles();")), context);
    runInNewContext(source.slice(source.indexOf("filterButtons.forEach(btn =>"),
        source.indexOf("\nviewToggle.addEventListener(")), context);
    return {context,tabs};
}
test("A versioned link keeps its family selected when the type picker loads", async () => {
    for (const [type, family] of [["ReSeam:v1", "Reseam"], ["Reseam:2-beta", "Reseam"], ["Morphe:v2", "Morphe:V1"]]) {
        const saved = storage(), prefs = createBrowsePreferences(() => saved);
        prefs.save("bundles", {type});
        const {context} = await frontend(createBrowsePreferences(() => saved), [
            {id:"new", version:"v2", source:{url:"https://github.com/a/b"}, bundle_type:family, is_latest:true}
        ]);
        assert.equal(context.currentBundleType, family, type);
        assert.equal(context.bundleTypeFilter.value, family, type);
    }
});
test("Switching tabs restores controls and a selected historical release", async () => {
    const prefs = createBrowsePreferences(() => storage());
    prefs.save("bundles", {search:"Bundle Search",package:"com.video",source:"https://github.com/a/b",
        version:"v1",type:"Morphe:V1",release:"all",grid:false});
    const {context:c,tabs} = await frontend(prefs);
    assert.equal(c.input.value,"Bundle Search");
    assert.equal(c.currentBundleVersion,"v1");
    assert.equal(c.allBundles[0].id,"old");
    tabs[1].click();
    assert.equal(c.input.value,"");
    assert.equal(c.currentSourceUrl,"");
    assert.equal(c.currentBundleVersion,"");
    c.input.value="Video App";
    c.packageFilter.value="19.16";
    c.currentFilter="latest";
    tabs[0].click();
    assert.equal(c.input.value,"Bundle Search");
    assert.equal(c.packageFilter.value,"com.video");
    assert.equal(c.currentBundleVersion,"v1");
    assert.equal(c.allBundles[0].id,"old");
    tabs[1].click();
    assert.equal(c.input.value,"Video App");
    assert.equal(c.packageFilter.value,"19.16");
    assert.equal(c.currentFilter,"latest");
});
test("Changing the changelog source clears old rows before the new history resolves", async () => {
    const prefs = createBrowsePreferences(() => storage());
    prefs.activate("changelogs");
    prefs.save("changelogs", { source: "https://github.com/a/b" });
    const {context:c} = await frontend(prefs);
    assert.equal(c.sourceVersions.length, 2);
    let resolveHistory, clears = 0;
    c.catalog.historyBundles = () => new Promise(resolve => { resolveHistory = resolve; });
    c.releaseFeed.replaceChildren = () => { clears++; };
    const next = "https://github.com/b/c";
    const selection = c.selectSource(next);
    assert.equal(clears, 1);
    assert.equal(c.sourceVersions.length, 0);
    assert.equal(c.bundleVersionFilter.disabled, true);
    resolveHistory([{id:"other",version:"v1",source:{url:next},bundle_type:"Morphe:V1"}]);
    await selection;
    assert.equal(c.sourceVersions[0].id, "other");
    assert.equal(c.bundleVersionFilter.disabled, false);
});

for (const [field,key] of [["input","search"],["packageFilter","package"]]) {
    test(`Browser history supersedes an older ${key} composition`, async () => {
        const prefs = createBrowsePreferences(() => storage());
        const {context:c} = await frontend(prefs);
        const source = await readFile(new URL("../../web/app.js",import.meta.url),"utf8");
        c.bindSearchInput = bindSearchInput;
        c.renderAfterInput = () => {};
        runInNewContext(source.slice(source.indexOf("bindSearchInput(input,"),
            source.indexOf('sourceFilter.addEventListener("change"')),c);
        let pop, opens = 0;
        c.window = {};
        c.createSiteNavigation = (_,handler) => { pop = handler; return c.navigation; };
        const line = source.split("\n").find(line => line.startsWith("const navigation = createSiteNavigation"));
        runInNewContext(line,c);
        const control = c[field];
        const route = {tab:"bundles",browse:prefs.read("bundles"),detail:{kind:"bundle",id:"old"}};
        c.navigation.read = () => route;
        c.navigation.write = next => { route.detail = next.detail; return true; };
        c.virtualizer = {};
        c.detailsBrowser.openBundle = async () => { opens++; };
        control.handlers.compositionstart();
        control.value = "日本";
        control.handlers.input({isComposing:true});
        await pop(route);
        assert.equal(opens,1);
        control.handlers.compositionend();
        control.handlers.input();
        assert.equal(control.value,"");
        assert.equal(route.detail.id,"old");
        assert.equal(prefs.read("bundles")[key],"");
        control.value = "new";
        control.handlers.input();
        assert.equal(route.detail,null);
        assert.equal(prefs.read("bundles")[key],"new");
    });

    test(`Active ${key} composition prevents a late shared dialog from taking focus`, async () => {
        const source = await readFile(new URL("../../web/app.js",import.meta.url),"utf8");
        for (const startup of [false,true]) {
            const prefs = createBrowsePreferences(() => storage());
            const {context:c} = await frontend(prefs);
            c.bindSearchInput = bindSearchInput;
            c.renderAfterInput = () => {};
            runInNewContext(source.slice(source.indexOf("bindSearchInput(input,"),
                source.indexOf('sourceFilter.addEventListener("change"')),c);
            const control = c[field];
            let finish, opens = 0;
            c.catalog.historyBundles = () => new Promise(resolve => { finish = resolve; });
            c.detailsBrowser.openBundle = async () => { opens++; };
            const route = {tab:"bundles",browse:{},detail:{kind:"bundle",id:"old",
                source:"https://github.com/a/b",version:"v1",section:"patches"}};
            if (startup) control.handlers.compositionstart();
            const pending = c.restoreNavigation(route);
            if (!startup) control.handlers.compositionstart();
            control.value = "日本";
            control.handlers.input({isComposing:true});
            finish([]);
            await pending;
            assert.equal(opens,0,`startup=${startup}`);
            assert.equal(control.value,"日本");
            assert.equal(prefs.read("bundles")[key],"");
            control.handlers.compositionend();
            assert.equal(prefs.read("bundles")[key],"日本");
        }
    });

    test(`Source history preserves active ${key} composition until commit`, async () => {
        const prefs = createBrowsePreferences(() => storage());
        const {context:c,tabs} = await frontend(prefs);
        const source = await readFile(new URL("../../web/app.js",import.meta.url),"utf8");
        c.bindSearchInput = bindSearchInput;
        c.renderAfterInput = () => {};
        runInNewContext(source.slice(source.indexOf("bindSearchInput(input,"),
            source.indexOf('sourceFilter.addEventListener("change"')),c);
        const control = c[field];
        control.value = "Old".repeat(180);
        control.handlers.input();
        const committed = prefs.read("bundles")[key];
        assert.equal(committed,control.value.slice(0,512));
        let finish;
        c.catalog.historyBundles = () => new Promise(resolve => { finish = resolve; });
        const pending = c.selectSource("https://github.com/a/b");
        control.value = "日本";
        control.handlers.input({isComposing:true});
        finish([]);
        await pending;
        assert.equal(control.value,"日本");
        assert.equal(prefs.read("bundles")[key],committed);
        control.handlers.compositionend();
        assert.equal(prefs.read("bundles")[key],"日本");
        control.value = "日本語";
        control.handlers.input({isComposing:true});
        tabs[1].click();
        assert.equal(control.value,"");
        assert.equal(prefs.read("bundles")[key],"日本");
    });
}

test("A queued search cannot render old cards during a source change", async () => {
    const {context: c} = await frontend(createBrowsePreferences(() => storage()));
    let runTimer, finishHistory;
    let renders = 0, clears = 0;
    c.setTimeout = callback => { runTimer = callback; };
    c.clearTimeout = () => {};
    c.renderFilteredBundles = () => { renders++; };
    c.clearVirtualizer = () => { clears++; };
    c.filteredBundles = c.allBundles.slice();
    c.catalog.historyBundles = () => new Promise(resolve => { finishHistory = resolve; });

    c.renderAfterInput();
    const selection = c.selectSource("https://github.com/a/b");
    runTimer();
    assert.equal(renders, 0);
    assert.equal(clears, 1);
    assert.equal(c.filteredBundles.length, 0);
    assert.equal(c.status.textContent, "Loading source versions...");
    finishHistory([]);
    await selection;
    assert.equal(renders, 1);
});

test("Removed sources, versions and bundle types do not restore hidden active filters", async () => {
    const prefs = createBrowsePreferences(() => storage());
    prefs.save("bundles", {source:"https://github.com/deleted/repo",version:"v0",type:"Removed",release:"all"});
    const {context:c} = await frontend(prefs);
    assert.equal(c.currentSourceUrl,"");
    assert.equal(c.currentBundleVersion,"");
    assert.equal(c.currentBundleType,"");
    assert.equal(c.bundleVersionFilter.disabled,true);
    assert.equal(c.allBundles[0].id,"new");
});


test("Switching sources rebuilds versions after clearing a retired bundle type", async () => {
    const url = "https://github.com/a/b", other = "https://github.com/c/d";
    const prefs = createBrowsePreferences(() => storage());
    prefs.save("bundles", {source:url,type:"ReVanced:v21",release:"all",version:"v1"});
    const {context:c} = await frontend(prefs, [
        {id:"new",version:"v2",source:{url},bundle_type:"Morphe:V1",is_latest:true},
        {id:"old",version:"v1",source:{url},bundle_type:"ReVanced:v21",is_latest:false},
        {id:"other",version:"v3",source:{url:other},bundle_type:"Morphe:V1",is_latest:true}
    ]);
    assert.equal(c.currentBundleType,"ReVanced:v21");
    await c.selectSource(other);
    assert.equal(c.currentBundleType,"");
    assert.equal(c.currentBundleVersion,"");
    assert(c.bundleVersionFilter.options.some(option => option.value === "v3"));
    assert.equal(prefs.read("bundles").source,other);
});

test("Historical versions are selectable before loading changelogs", async () => {
    const prefs = createBrowsePreferences(() => storage());
    prefs.save("bundles", { source: "https://github.com/a/b", release: "all" });
    const { context: c, tabs } = await frontend(prefs);
    c.catalog = { async historyBundles() { return []; }, file() { assert.fail("Unexpected detail request"); } };
    await c.selectBundleVersion("v1");
    assert.equal(c.allBundles[0].id, "old");
    assert.equal(prefs.read("bundles").version, "v1");
    tabs[1].click();
    assert.equal(c.currentBundleVersion, "");
    tabs[0].click();
    assert.equal(c.currentBundleVersion, "v1");
    await c.selectSource("");
    assert.equal(c.currentBundleVersion, "");
});


test("A pending source history cannot clear a version restored by tab navigation",async()=>{
    const prefs=createBrowsePreferences(()=>storage());
    const url="https://github.com/a/b";
    prefs.save("bundles",{source:url,release:"all"});
    const {context:c,tabs}=await frontend(prefs);
    let resolve;
    const history = new Promise(done => { resolve = done; });
    c.catalog={historyBundles:()=>history};
    const pending=c.selectSource(url);
    tabs[1].click();
    prefs.save("bundles",{source:url,version:"v1",release:"all"});
    tabs[0].click();
    assert.equal(c.currentBundleVersion,"v1");
    resolve([]);
    await pending;
    assert.equal(c.currentBundleVersion,"v1");
    assert.equal(prefs.read("bundles").version,"v1");
});

test("Failed source history keeps the latest source release selectable", async () => {
    const { context: c } = await frontend(createBrowsePreferences(() => storage()));
    c.recoverGeneration = async () => false;
    c.catalog = { async historyBundles() { throw new Error("Offline"); } };
    await c.selectSource("https://github.com/a/b");
    assert.equal(c.currentSourceUrl, "https://github.com/a/b");
    assert.equal(c.bundleVersionFilter.disabled, false);
    assert(c.bundleVersionFilter.options.some(option => option.value === "v2"));
    assert.match(c.historyWarning.textContent, /Older versions could not be loaded/);
});

test("A source error awaiting generation recovery cannot overwrite a newer view",async()=>{
    const prefs=createBrowsePreferences(()=>storage());
    const url="https://github.com/a/b";
    prefs.save("bundles",{source:url,release:"all"});
    const {context:c}=await frontend(prefs);
    let finishRecovery,started;
    const recovering=new Promise(done=>{started=done;});
    c.status={textContent:"Current view"};
    c.recoverGeneration=()=>{started();return new Promise(done=>{finishRecovery=done;});};
    c.catalog={historyBundles:async()=>{throw new Error("Old request failed");}};
    const pending=c.selectSource(url);
    await recovering;
    await c.selectSource("");
    c.status.textContent = "Current view";
    finishRecovery(false);
    await pending;
    assert.equal(c.status.textContent,"Current view");
    assert.equal(c.historyWarning.textContent, "");
});

test("Startup retries a retired catalog once without mixing generations", async () => {
    const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
    const startup = source.slice(source.indexOf("async function loadBundles("),
        source.indexOf("\nlet catalogRefreshTimer;"));
    for (const mode of ["changed", "unchanged", "retiredAgain", "offline"]) {
        const {context:c} = await frontend(createBrowsePreferences(() => storage()));
        let opens = 0, reads = 0;
        Object.assign(c, {
            catalog:null, navigationReady:false, retry:node(), statsPanel:node(), console:{error(){}},
            fetch:async () => ({ok:true, json:async () => ({catalog_backend:"d1"})}),
            async openCatalog() {
                const id = ++opens;
                return {manifest:{generation:mode === "unchanged" ? "same" : String(id)},
                    async apps() { return [id]; },
                    async bundles() {
                        reads++;
                        if (id === 1 || mode === "retiredAgain")
                            throw Object.assign(new Error(mode), {generationUnavailable:mode !== "offline"});
                        return c.summaries;
                    }};
            },
            scheduleCatalogRefresh(){}, latestReleaseIds:() => new Set(), renderStats(){},
            renderCache:new Map(), bundlePatches(){}, populateSourceOptions(){}
        });
        runInNewContext(startup, c);
        assert.equal(await c.loadBundles(), mode === "changed", mode);
        assert.equal(opens, mode === "offline" ? 1 : 2);
        assert.equal(reads, ["unchanged", "offline"].includes(mode) ? 1 : 2);
        if (mode === "changed") assert.deepEqual(c.applications,[2]);
        else { assert.equal(c.catalog,null); assert.equal(c.retry.hidden,false); }
    }
});

test("Saved source history shares the startup retry and keeps usable lists on failure", async () => {
    const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
    const startup = source.slice(source.indexOf("async function loadBundles("),
        source.indexOf("\nlet catalogRefreshTimer;"));
    for (const mode of ["changed", "offline", "busy", "twice"]) {
        const saved = storage(), prefs = createBrowsePreferences(() => saved);
        prefs.save("bundles", {source:"https://github.com/a/b"});
        const {context:c} = await frontend(prefs);
        let opens = 0, histories = 0;
        c.navigation.read = () => null;
        Object.assign(c, {
            catalog:null, navigationReady:false, retry:node(), statsPanel:node(),
            fetch:async () => ({ok:true, json:async () => ({})}),
            async openCatalog() {
                const id = ++opens;
                return {manifest:{generation:String(id)}, apps:async () => [id],
                    async bundles() {
                        if (id === 2 && mode === "offline") throw new Error("offline");
                        return c.summaries;
                    },
                    async historyBundles() {
                        histories++;
                        if (id === 1 || mode === "twice")
                            throw Object.assign(new Error(mode), {generationUnavailable:mode !== "busy"});
                        return [];
                    }};
            },
            mergeBundles:rows => rows, scheduleCatalogRefresh(){}, latestReleaseIds:() => new Set(),
            renderStats(){}, renderCache:new Map(), bundlePatches(){}, populateSourceOptions(){}
        });
        runInNewContext(startup, c);
        assert.equal(await c.loadBundles(), true, mode);
        assert.equal(histories, ["offline", "busy"].includes(mode) ? 1 : 2, mode);
        assert.equal(opens, mode === "busy" ? 1 : 2, mode);
        assert.deepEqual(c.applications, [histories]);
        assert.equal(c.catalog.manifest.generation, String(histories));
        assert.equal(c.historyWarning.textContent.includes("Older versions could not be loaded"), mode !== "changed");
    }
});

test("Startup only requests history for the visible source and reports a failure once", async () => {
    const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
    const startup = source.slice(source.indexOf("async function loadBundles("),
        source.indexOf("\nlet catalogRefreshTimer;"));
    const url = "https://github.com/a/b";
    for (const shared of [false, true]) {
        const prefs = createBrowsePreferences(() => storage());
        prefs.save("apps", {source:"https://github.com/inactive/app"});
        if (shared) prefs.save("bundles", {source:url});
        const {context: c} = await frontend(prefs);
        const requested = [];
        const api = {
            bundles: async () => c.summaries,
            apps: async () => [],
            async historyBundles(selected) { requested.push(selected); throw new Error("Busy"); }
        };
        Object.assign(c, {
            navigationReady:false, retry:node(), fetch:async () => ({ok:true, json:async () => ({})}),
            openCatalog:async () => api, scheduleCatalogRefresh(){}, latestReleaseIds:() => new Set(),
            renderStats(){}, renderCache:new Map(), bundlePatches(){}, populateSourceOptions(){},
            recoverGeneration:async () => false
        });
        c.navigation.read = () => shared ? {tab:"bundles", browse:{source:url}, detail:null} : null;
        runInNewContext(startup, c);
        assert.equal(await c.loadBundles(), true);
        assert.deepEqual(requested, shared ? [url] : []);
        if (shared) assert.match(c.historyWarning.textContent, /Older versions could not be loaded/);
    }
});

test("A shared source link shows known releases when its history is unavailable", async () => {
    const { context: c } = await frontend(createBrowsePreferences(() => storage()));
    const url = "https://github.com/a/b";
    c.catalog = { async historyBundles() { throw new Error("History unavailable"); } };
    c.recoverGeneration = async () => false;
    await c.restoreNavigation({ tab: "bundles", browse: { source: url, version: "v1", release: "all" } });
    assert.equal(c.currentSourceUrl, url);
    assert.equal(c.currentBundleVersion, "v1");
    assert.match(c.historyWarning.textContent, /Older versions could not be loaded/);
});

test("Unavailable history preserves a shared release filter until it can be validated", async () => {
    const prefs = createBrowsePreferences(() => storage());
    const {context: c} = await frontend(prefs);
    const source = "https://github.com/history/only";
    const route = {tab:"bundles", browse:{source, version:"v0", release:"all"}};
    c.catalog = {async historyBundles() { throw new Error("Rate limited"); }};
    c.recoverGeneration = async () => false;
    await c.restoreNavigation(route);
    assert.equal(c.currentSourceUrl, source);
    assert.equal(c.currentBundleVersion, "v0");
    assert.equal(c.bundleVersionFilter.disabled, false);
    assert.equal(c.allBundles.length, 0);
    assert.equal(prefs.read("bundles").version, "v0");

    const app = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
    const render = app.slice(app.indexOf("async function renderFilteredBundles("),
        app.indexOf("\nfunction renderFilteredApps("));
    await runInNewContext(render + "\nrenderFilteredBundles();", {
        ...c, currentSearchQuery: "older release", filteredBundles: []
    });
    assert.match(c.historyWarning.textContent, /Older versions could not be loaded/);
    assert.equal(c.historyRetry.hidden, false);
    assert.equal(c.status.textContent, "");
    assert.equal(c.resetFilters.hidden, false);

    c.catalog.historyBundles = async () => [];
    await c.restoreNavigation(route);
    assert.equal(c.historyWarning.textContent, "");
    assert.equal(c.currentSourceUrl, "");
    assert.equal(c.currentBundleVersion, "");
});

test("Restoring a removed version replaces the URL while keeping the linked detail", async () => {
    const {context: c} = await frontend(createBrowsePreferences(() => storage()));
    const source = "https://github.com/a/b";
    const detail = {kind:"bundle", id:"old", source, version:"v1"};
    const route = {tab:"bundles", browse:{source, version:"retired", release:"all"}, detail};
    const writes = [];
    c.navigation = {read: () => route, write: (next, options) => writes.push({next, options})};
    c.catalog.historyBundles = async () => c.summaries;
    await c.restoreNavigation(route);
    assert.equal(writes.length, 1);
    assert.equal(writes[0].options.replace, true);
    assert.equal(writes[0].next.browse.source, source);
    assert.equal(writes[0].next.browse.version, "");
    assert.equal(writes[0].next.detail, detail);
});

test("Editing the search during a failed catalog recovery unlocks the source filter", async () => {
    const {context: c} = await frontend(createBrowsePreferences(() => storage()));
    const url = "https://github.com/a/b";
    let start, finish;
    const started = new Promise(resolve => { start = resolve; });
    c.catalog.historyBundles = async () => { throw new Error("Catalog changed"); };
    c.recoverGeneration = () => { start(); return new Promise(resolve => { finish = resolve; }); };
    const pending = c.restoreNavigation({tab:"bundles", browse:{source:url, version:"v0", release:"all"}});
    await started;
    c.input.value = "new search";
    c.saveBrowsePreferences({userAction:true});
    finish(false);
    await pending;
    assert.equal(c.bundleVersionFilter.disabled, false);
    assert.equal(c.historyRetry.hidden, false);
    assert.equal(c.currentBundleVersion, "v0");
    assert.equal(c.input.value, "new search");
});

test("Reselecting a source retries history without losing the requested release", async () => {
    const url = "https://github.com/a/b";
    const prefs = createBrowsePreferences(() => storage());
    const {context: c} = await frontend(prefs);
    c.catalog = {async historyBundles() { throw new Error("Busy"); }};
    c.recoverGeneration = async () => false;
    await c.restoreNavigation({tab:"bundles", browse:{source:url, version:"v0", release:"all"}});
    await c.selectSource(url);
    assert.equal(prefs.read("bundles").version, "v0");
    assert.equal(c.allBundles.length, 0);

    c.catalog.historyBundles = async () => [
        {id:"older", version:"v0", source:{url}, bundle_type:"Morphe:V1", is_latest:false}
    ];
    await c.selectSource(url);
    assert.equal(c.bundleVersionFilter.value, "v0");
    assert.equal(c.historyWarning.textContent, "");
    assert.equal(c.historyRetry.hidden, true);
    assert.deepEqual(Array.from(c.allBundles, bundle => bundle.id), ["older"]);
    assert.equal(prefs.read("bundles").version, "v0");
});

test("A shared historical bundle loads source history before opening the selected section", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    const url="https://github.com/a/b", opened=[], requested=[];
    c.catalog={async historyBundles(source) {
        requested.push(source);
        return [{id:"history",version:"v0",source:{url},bundle_type:"Morphe:V1",is_latest:false}];
    }};
    c.detailsBrowser.openBundle=async (bundle,options)=>opened.push({bundle,options});
    await c.restoreNavigation({tab:"bundles",browse:{release:"latest"},
        detail:{kind:"bundle",id:"history",source:url,version:"v0",section:"changelog"}});
    assert.deepEqual(requested,[url]);
    assert.equal(opened.length,1);
    assert.equal(opened[0].bundle.version,"v0");
    assert.equal(opened[0].options.section,"changelog");
    assert.equal(opened[0].options.notify,false);
});

test("A shared changelog opens without waiting for the archive or the linked source's history", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    const url = "https://github.com/a/b";
    let finishFeed, recordOpened, historyReads = 0;
    const feed = new Promise(resolve => { finishFeed = resolve; });
    const opened = new Promise(resolve => { recordOpened = resolve; });
    c.catalog = {
        async historyBundles() { historyReads++; return []; },
        async file(path) {
            assert.equal(path, "bundles/historic.json");
            return {id:"historic",version:"v0",source:{url},bundle_type:"Morphe:V1"};
        }
    };
    c.renderFilteredBundles = () => feed;
    c.detailsBrowser.openBundle = async bundle => recordOpened(bundle.id);
    const pending = c.restoreNavigation({tab:"changelogs",browse:{},
        detail:{kind:"bundle",id:"historic",source:url,version:"v0",section:"changelog"}});
    const openedBeforeFeed = await Promise.race([opened, pending, new Promise(resolve => setImmediate(resolve))]);
    finishFeed();
    await pending;
    assert.equal(openedBeforeFeed, "historic");
    assert.equal(historyReads, 0);
});

test("Closing a linked changelog and searching preserve its pending source and version", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    const url = "https://github.com/a/b";
    const row = {id:"historic",version:"v0",source:{url},bundle_type:"Morphe:V1"};
    let finishHistory, recordOpened;
    const history = new Promise(resolve => { finishHistory = resolve; });
    const opened = new Promise(resolve => { recordOpened = resolve; });
    c.catalog = { historyBundles: () => history, async file() { return row; } };
    c.detailsBrowser.openBundle = async bundle => recordOpened(bundle.id);
    const pending = c.restoreNavigation({tab:"changelogs",browse:{source:url,version:"v0"},
        detail:{kind:"bundle",id:"historic",source:url,version:"v0",section:"changelog"}});
    const openedFirst = await Promise.race([opened, new Promise(resolve => setImmediate(resolve))]);
    c.writeNavigation({detail:null}, {userAction:true});
    assert.equal(c.bundleVersionFilter.disabled, true);
    c.input.value = "New search";
    c.saveBrowsePreferences({userAction:true});
    finishHistory([row]);
    await pending;
    assert.equal(openedFirst, "historic");
    assert.equal(c.currentBundleVersion, "v0");
    assert.equal(c.bundleVersionFilter.disabled, false);
    assert.equal(c.currentSearchQuery, "new search");
    assert(c.bundleVersionFilter.options.some(option => option.value === "v0"));
});

test("A legacy changelog link falls back to the same source and version on a missing ID", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    const url = "https://github.com/a/b", reads = [], opened = [];
    c.catalog = {
        async file(path) {
            reads.push(path);
            throw Object.assign(new Error("Bundle not found"), {status:404});
        },
        async historyBundles(source) {
            reads.push(source);
            return [{id:"replacement",version:"v0",source:{url},bundle_type:"Morphe:V1"}];
        }
    };
    c.detailsBrowser.openBundle = async bundle => opened.push(bundle.id);
    await c.restoreNavigation({tab:"changelogs",browse:{},
        detail:{kind:"bundle",id:"retired",source:url,version:"v0",section:"changelog"}});
    assert.deepEqual(reads, ["bundles/retired.json", url]);
    assert.deepEqual(opened, ["replacement"]);
});

test("Failed changelog rollovers preserve only results matching the current filters", async () => {
    const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
    const start = source.indexOf("async function renderReleaseFeed(");
    const end = source.indexOf("\nfunction renderReleaseEntry(", start);
    const entry = {};
    const children = [entry];
    const c = {
        catalog: {changelogBundles: async () => { throw new Error("History unavailable"); }},
        currentTab: "changelogs", currentSourceUrl:"", currentBundleVersion:"",
        currentBundleType:"", currentFilter:"all", currentSearchQuery:"",
        searchSequence:1, displayedChangelogFilters: JSON.stringify(["","","","all",""]),
        status:{textContent:""}, recoverGeneration:async () => false,
        document:{createElement: () => node()},
        releaseFeed:{
            querySelector: selector => selector === ".release-day, .changelog-calendar" && children.includes(entry) ? entry : null,
            replaceChildren: () => { children.length = 0; },
            prepend: element => children.unshift(element),
            append: element => children.push(element)
        }
    };
    runInNewContext(source.slice(start,end),c);
    await c.renderReleaseFeed(1);
    assert.equal(children[1],entry);
    assert.match(c.status.textContent,/Showing previous results/);
    c.currentSearchQuery = "different source";
    await c.renderReleaseFeed(1);
    assert.equal(children.length,1);
    assert.notEqual(children[0],entry);
    assert.match(c.status.textContent,/Please try again/);
});

test("A slow shared-link request cannot reopen details after the user changes tabs", async () => {
    const {context:c,tabs} = await frontend(createBrowsePreferences(() => storage()));
    let resolve;
    const waiting=new Promise(done=>resolve=done), opened=[];
    c.catalog={historyBundles:()=>waiting};
    c.detailsBrowser.openBundle=async bundle=>opened.push(bundle);
    const pending=c.restoreNavigation({tab:"bundles",browse:{release:"latest"},
        detail:{kind:"bundle",id:"old",source:"https://github.com/a/b",version:"v1",section:"patches"}});
    tabs[1].click();
    resolve([]);
    await pending;
    assert.equal(c.currentTab,"apps");
    assert.equal(opened.length,0);
});

test("Shared links cannot bypass disabled sources in a static catalog", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    let filesRead = 0;
    c.catalog={async file(){filesRead++;return {id:"disabled"};}};
    c.status={textContent:""};
    c.recoverGeneration=async()=>false;
    await c.restoreNavigation({tab:"bundles",browse:{},detail:{
        kind:"bundle",id:"disabled",section:"patches"
    }});
    assert.equal(filesRead,0);
    assert.match(c.status.textContent,/no longer in the catalog/);
});

test("Shared details finish opening after a catalog generation recovery", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    const opened=[],url="https://github.com/a/b";
    let attempts=0;
    c.catalog={async historyBundles() {
        if (++attempts===1) throw Object.assign(new Error("Catalog changed"),{generationUnavailable:true});
        return [];
    }};
    c.recoverGeneration=async()=>{c.saveBrowsePreferences();return true;};
    c.detailsBrowser.openBundle=async bundle=>opened.push(bundle);
    await c.restoreNavigation({tab:"bundles",browse:{},detail:{
        kind:"bundle",id:"old",source:url,version:"v1",section:"patches"
    }});
    assert.equal(attempts,2);
    assert.equal(opened.length,1);
    assert.equal(opened[0].bundleType,"Morphe:V1");
});

test("Tab selection during catalog startup replaces a pending shared detail", async () => {
    const {context:c,tabs} = await frontend(createBrowsePreferences(() => storage()));
    c.navigationReady=false;
    let route={tab:"bundles",browse:{},detail:{kind:"bundle",id:"old"}};
    c.navigation={read:()=>route,write:next=>{route=next;}};
    tabs[1].click();
    assert.equal(route.tab,"apps");
    assert.equal(route.detail,null);
});

test("Unchanged URL writes do not cancel a shared link while history is loading", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    let resolve;
    const waiting=new Promise(done=>resolve=done),opened=[];
    c.catalog={historyBundles:()=>waiting};
    c.navigation.write=()=>false;
    c.detailsBrowser.openBundle=async bundle=>opened.push(bundle);
    const pending=c.restoreNavigation({tab:"bundles",browse:{},detail:{
        kind:"bundle",id:"old",source:"https://github.com/a/b",version:"v1",section:"patches"
    }});
    c.saveBrowsePreferences();
    resolve([]);
    await pending;
    assert.equal(opened.length,1);
});

test("Typing during catalog startup cancels the pending detail and shares the new filter", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    c.navigationReady=false;
    c.renderAfterInput=()=>{};
    let route={tab:"bundles",browse:{},detail:{kind:"bundle",id:"old"}};
    c.navigation={read:()=>route,write:next=>{route=next;return true;}};
    const source=await readFile(new URL("../../web/app.js",import.meta.url),"utf8");
    c.bindSearchInput=bindSearchInput;
    runInNewContext(source.slice(source.indexOf("bindSearchInput(input,"),
        source.indexOf("\nbindSearchInput(packageFilter,")),c);
    c.input.value="New search";
    c.input.handlers.input();
    assert.equal(route.detail,null);
    assert.equal(route.browse.search,"New search");
    route.detail={kind:"bundle",id:"old"};
    c.input.value="日本語";
    c.input.handlers.input({isComposing:true});
    c.navigationReady=true;
    c.saveBrowsePreferences();
    assert.equal(route.browse.search,"New search");
    assert.equal(route.detail.id,"old");
    c.input.handlers.compositionend();
    assert.equal(route.detail,null);
    assert.equal(route.browse.search,"日本語");
});

test("Catalog recovery may canonicalize a shared URL without dropping its detail", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    const opened=[],url="https://github.com/a/b";
    let attempts=0;
    let route={tab:"bundles",browse:{},detail:{
        kind:"bundle",id:"old",source:url,version:"v1",section:"patches"
    }};
    c.navigation={read:()=>route,write:next=>{route=next;return true;}};
    c.catalog={async historyBundles() {
        if (++attempts===1) throw Object.assign(new Error("Catalog changed"),{generationUnavailable:true});
        return [];
    }};
    // The recovered catalog renders and fills in default URL filters/layout.
    c.recoverGeneration=async()=>{c.saveBrowsePreferences();return true;};
    c.detailsBrowser.openBundle=async bundle=>opened.push(bundle);
    await c.restoreNavigation(route);
    assert.equal(attempts,2);
    assert.equal(opened.length,1);
});

test("User navigation during catalog recovery cancels the earlier shared detail", async () => {
    const {context:c,tabs} = await frontend(createBrowsePreferences(() => storage()));
    const opened=[];
    let recovering,finishRecovery;
    const started=new Promise(resolve=>recovering=resolve);
    c.catalog={async historyBundles() {throw new Error("Catalog changed");}};
    c.recoverGeneration=()=>{recovering();return new Promise(resolve=>finishRecovery=resolve);};
    c.detailsBrowser.openBundle=async bundle=>opened.push(bundle);
    const pending=c.restoreNavigation({tab:"bundles",browse:{},detail:{
        kind:"bundle",id:"old",source:"https://github.com/a/b",version:"v1",section:"patches"
    }});
    await started;
    tabs[1].click();
    finishRecovery(true);
    await pending;
    assert.equal(c.currentTab,"apps");
    assert.equal(opened.length,0);
});

test("Returning to a cleared changelog tab reloads its saved source and feed", async () => {
    const prefs = createBrowsePreferences(() => storage());
    const source = "https://github.com/a/b";
    prefs.save("changelogs", {source});
    prefs.activate("changelogs");
    const {context:c, tabs} = await frontend(prefs);
    const reads = [], renders = [];
    c.catalog.historyBundles = async url => { reads.push(url); return []; };
    c.renderFilteredBundles = () => renders.push(c.currentTab);
    c.releaseFeed.querySelector = () => null;
    c.displayedChangelogFilters = JSON.stringify([source, "", "", "all", ""]);
    c.repaintChangelogs = () => {};
    tabs[0].click();
    tabs[2].click();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(reads, [source]);
    assert.deepEqual(renders, ["bundles", "changelogs"]);
});

test("Back from a broken shared link restores the previous browse status without repainting", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    c.virtualizer = {};
    c.status.textContent = "2 bundles";
    c.recoverGeneration = async () => false;
    c.renderFilteredBundles = () => assert.fail("The browse view should be reused");
    const failed = {tab:"bundles", browse:{}, detail:{kind:"bundle", id:"missing"}};
    const back = {tab:"bundles", browse:{}, detail:null};
    await c.restoreNavigation(failed);
    assert.match(c.status.textContent, /Unable to open shared link/);
    await c.restoreNavigation(back);
    assert.equal(c.status.textContent, "2 bundles");
    await c.restoreNavigation(failed);
    c.status.textContent = "3 bundles";
    await c.restoreNavigation(back);
    assert.equal(c.status.textContent, "3 bundles");
});

test("Detail-only navigation prefers an exact historical ID over a matching release tag", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    const source = "https://github.com/a/b", opened = [], reads = [];
    const stable = {id:"aa", source:{url:source}, version:"v1", bundle_type:"Morphe:V1", is_prerelease:false};
    c.summaries = [stable];
    c.virtualizer = {};
    c.renderFilteredBundles = () => assert.fail("The browse view should be reused");
    c.catalog = {
        async file(path) { reads.push(path); return {...stable, id:"bb", is_prerelease:true}; },
        async historyBundles() { assert.fail("The exact ID should not require loading history"); }
    };
    c.detailsBrowser.openBundle = async bundle => opened.push(bundle.id);
    await c.restoreNavigation({tab:"bundles", browse:{}, detail:{kind:"bundle", id:"bb", source, version:"v1"}});
    assert.deepEqual(opened, ["bb"]);
    assert.deepEqual(reads, ["bundles/bb.json"]);
});

test("Detail-only navigation preserves rendered cards and resolves a replaced historical ID", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    const source = "https://github.com/a/b", opened = [];
    c.virtualizer = {};
    c.renderFilteredBundles = () => assert.fail("The browse view should be reused");
    c.catalog = {
        async file() { throw Object.assign(new Error("Missing bundle"), {status:404}); },
        async historyBundles(url) {
            assert.equal(url, source);
            return [{id:"replacement", source:{url}, version:"v0", bundle_type:"Morphe:V1"}];
        }
    };
    c.recoverGeneration = async () => false;
    c.detailsBrowser.openBundle = async bundle => opened.push(bundle.id);
    await c.restoreNavigation({tab:"bundles", browse:{}, detail:{kind:"bundle", id:"retired", source, version:"v0"}});
    await c.restoreNavigation({tab:"bundles", browse:{}, detail:null});
    assert.deepEqual(opened, ["replacement"]);
});

test("Shared app details respect the requested release channel and package version", async () => {
    const {context:c} = await frontend(createBrowsePreferences(() => storage()));
    const app = {package_name:"com.video", app_name:"Video", bundles:[
        {bundle_id:"new", versions:["2"], patch_count:1}, {bundle_id:"old", versions:["1"], patch_count:1}
    ]};
    c.applications = [app];
    const opened = [];
    c.detailsBrowser.openApp = selected => opened.push(selected.bundles.map(row => row.bundle_id));
    const detail = {kind:"app", package:app.package_name};
    await c.restoreNavigation({tab:"apps", browse:{release:"prerelease"}, detail});
    await c.restoreNavigation({tab:"apps", browse:{release:"all", package:"com.video@1"}, detail});
    assert.deepEqual(opened.map(ids => Array.from(ids)), [[], ["old"]]);
});

async function appView(f, applications) {
    const catalog = new ApiCatalog("https://api.test");
    catalog.manifest = f.old.manifest;
    const requests = [], opened = [];
    catalog.fetcher = async input => {
        const url = new URL(input);
        const page = await f.request(url.pathname + url.search);
        requests.push(page.data.map(row => row.id));
        return Response.json(page);
    };
    const { context: c } = await frontend(createBrowsePreferences(() => storage()), await catalog.bundles());
    Object.assign(c, { catalog, applications, appBundleIds, filteredBundles:[], setupVirtualizer(){}, updateStatus(){},
        resetResultsScroll(){}, recoverGeneration:async () => false });
    c.detailsBrowser.openApp = app => opened.push(Array.from(app.bundles, row => row.bundle_id));
    const source = await readFile(new URL("../../web/app.js", import.meta.url), "utf8");
    runInNewContext(source.slice(source.indexOf("async function renderFilteredBundles("),
        source.indexOf("\nfunction renderApp(")), c);
    return { c, requests, opened };
}

test("App history loads matching IDs without a redundant D1 count", async t => {
    const { d1Fixture } = await import("./d1-fixture.js");
    const f = d1Fixture();
    t.after(() => f.sqlite.close());
    const {c} = await appView(f, []);
    const ids = [f.old.bundle.id, f.old.dev.id];
    f.queryLog.length = 0;
    const rows = await c.catalog.appHistory(ids);
    assert.deepEqual(rows.map(row => row.id).sort(), ids);
    assert.ok(f.queryLog.some(sql => sql.includes("catalog_records")));
    assert.equal(f.queryLog.filter(sql => sql.startsWith("SELECT COUNT(*) AS n FROM (")).length,0);
});

test("Static app history offers historical types only in the relevant view and restores a saved choice", async () => {
    const saved = storage(), source = {url:"https://github.com/a/b"}, other = {url:"https://github.com/c/d"};
    const summaries = [
        {id:"new", source, bundle_type:"ReVanced:v22", is_latest:true},
        {id:"old", source, bundle_type:"ReVanced:v21", is_latest:false},
        {id:"other", source:other, bundle_type:"ReVanced:v22", is_latest:true}
    ];
    const {context:c} = await frontend(createBrowsePreferences(() => saved), summaries);
    const hasOld = () => c.bundleTypeFilter.options.some(option => option.value === "ReVanced:v21");
    await c.restoreNavigation({tab:"apps", browse:{release:"latest"}});
    assert.equal(hasOld(), false);
    c.filterButtons.find(button => button.dataset.filter === "all").click();
    assert.equal(hasOld(), true);
    await c.selectSource(other.url);
    assert.equal(hasOld(), false);
    await c.selectSource(source.url);
    assert.equal(hasOld(), true);
    await c.restoreNavigation({tab:"apps", browse:{release:"all", type:"ReVanced:v21"}});
    const {context:reload} = await frontend(createBrowsePreferences(() => saved), summaries);
    assert.equal(reload.bundleTypeFilter.value, "ReVanced:v21");
    assert.deepEqual(Array.from(reload.eligibleAppBundles(), bundle => bundle.id), ["old"]);
    reload.filterButtons.find(button => button.dataset.filter === "latest").click();
    assert.equal(reload.bundleTypeFilter.value, "ReVanced:v21");
    assert.equal(reload.eligibleAppBundles().length, 0);
});

async function historicalTypeView(t, oldOnly = false) {
    const { d1Fixture } = await import("./d1-fixture.js");
    const f = d1Fixture();
    t.after(() => f.sqlite.close());
    const old = f.old.bundle.id, latest = f.old.dev.id;
    f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.is_latest',json('false')," +
        "'$.bundle_type','ReVanced:v21') WHERE kind='bundle' AND record_key=?").run(old);
    const bundles = [{bundle_id:old, versions:["1"], patch_count:1}];
    if (!oldOnly) bundles.push({bundle_id:latest, versions:["2"], patch_count:1});
    const view = await appView(f, [{package_name:"com.video", app_name:"Video", bundles}]);
    return {...view, old, latest};
}

test("App links retain their historical type while API history is pending and when filters exclude it", async t => {
    const {c, requests, opened, old, latest} = await historicalTypeView(t);
    const link = "https://example.test/?tab=apps&release=all&type=ReVanced:v21&app=com.video";
    await c.restoreNavigation(readSiteRoute(link + "&package=com.video@2"));
    assert.deepEqual(requests, [[latest]]);
    assert.equal(c.filteredBundles.length, 0);
    const load = c.restoreNavigation(readSiteRoute(link));
    const pending = [c.bundleTypeFilter.value, c.browsePreferences.read("apps").type];
    await load;
    assert.deepEqual(pending, ["ReVanced:v21", "ReVanced:v21"]);
    assert.equal(c.bundleTypeFilter.value, "ReVanced:v21");
    assert.deepEqual(c.filteredBundles[0].bundles.map(row => row.bundle_id), [old]);
    assert.deepEqual(opened, [[], [old]]);
    assert.deepEqual(requests, [[latest], [old]]);
});

test("Shared app details follow bundle version changes without pinning the Apps tab", async t => {
    const {c, opened, old, latest} = await historicalTypeView(t);
    const source = c.summaries[0].source.url, detail = {kind:"app", package:"com.video"};
    const navigate = (tab, version, release = "all") => {
        const url = siteRouteUrl("https://example.test/", {tab, browse:{source, version, release}, detail});
        return c.restoreNavigation(readSiteRoute(url));
    };
    await navigate("bundles", "v1");
    assert.deepEqual(Array.from(c.filteredBundles, row => row.id), [old]);
    await navigate("bundles", "v2-dev");
    assert.deepEqual(Array.from(c.filteredBundles, row => row.id), [latest]);
    await navigate("apps", "v2-dev");
    assert.equal(c.currentBundleVersion, "");
    await navigate("bundles", "v1", "latest");
    assert.equal(c.browsePreferences.read("bundles").version, "");
    assert.deepEqual(opened, [[old], [latest], [old, latest], [latest]]);
});

test("App links from Bundles keep the historical type without loading other apps", async t => {
    const {c, opened, old} = await historicalTypeView(t);
    c.applications.push({package_name:"com.other", app_name:"Other", bundles:[{bundle_id:"c".repeat(24), versions:["1"]}]});
    const load = c.catalog.appHistory.bind(c.catalog), reads = [];
    c.catalog.appHistory = (ids, current) => { reads.push(Array.from(ids)); return load(ids, current); };
    await c.restoreNavigation(readSiteRoute("https://example.test/?tab=bundles&release=all&type=ReVanced:v21&app=com.video"));
    assert.deepEqual(reads, [[old]]);
    assert.deepEqual(opened, [[old]]);
    assert.equal(c.bundleTypeFilter.value, "ReVanced:v21");
});

test("Latest app links exclude historical-only bundles before and after visiting All", async t => {
    const {c, requests, opened, old, latest} = await historicalTypeView(t, true);
    const route = readSiteRoute("https://example.test/?tab=apps&release=latest&app=com.video");
    await c.restoreNavigation(route);
    assert.deepEqual(requests, [[latest]]);
    await c.restoreNavigation({...route, browse:{release:"all"}});
    const types = c.bundleTypeFilter.options.map(option => option.value);
    await c.restoreNavigation(route);
    assert.deepEqual(opened, [[], [old], []]);
    assert.deepEqual(requests, [[latest], [old]]);
    assert.deepEqual(types, ["", "ReVanced:v21", "ReVanced:v22"]);
    assert.deepEqual(c.bundleTypeFilter.options.map(option => option.value), ["", "ReVanced:v22"]);
});

test("A shared all-source app restores historical cards and details without unrelated history", async () => {
    const { d1Fixture } = await import("./d1-fixture.js");
    const f = d1Fixture();
    try {
        const old = f.old.bundle.id, latest = f.old.dev.id;
        f.sqlite.prepare("UPDATE catalog_records SET data=json_set(data,'$.is_latest',json('false')) WHERE kind='bundle' AND record_key=?").run(old);
        const ref = (bundle_id, version) => ({bundle_id, versions:[version], patch_count:1});
        const unrelated = Array.from({length:161}, (_, i) => {
            const id = i.toString(16).padStart(24, "0");
            f.add("bundle", id, {...f.old.bundle, catalog_id:id, id:i+3, source_fk:1, is_latest:false});
            return ref(id, "3");
        });
        const apps = [{package_name:"com.video", app_name:"Video", bundles:[ref(latest,"2"), ref(old,"1"), ...unrelated]}];
        const { c } = await appView(f, apps);
        await c.restoreNavigation({tab:"apps", browse:{source:c.summaries[0].source.url, release:"all"}});
        c.packageFilter.value = c.currentPackageFilter = "com.video@1";
        await c.selectSource("");
        assert.deepEqual(c.filteredBundles[0].bundles.map(row => row.bundle_id), [old]);
        const url = siteRouteUrl("https://example.test/", {tab:"apps", browse:c.browsePreferences.read("apps"),
            detail:{kind:"app", package:c.filteredBundles[0].package_name}});
        assert.equal(url.searchParams.has("source"), false);
        const fresh = await appView(f, apps);
        await fresh.c.restoreNavigation(readSiteRoute(url));
        assert.deepEqual(fresh.c.filteredBundles.map(app => app.package_name), ["com.video"]);
        assert.deepEqual(fresh.opened, [[old]]);
        assert.deepEqual(fresh.requests, [[latest], [old]]);
        await fresh.c.renderFilteredBundles();
        assert.equal(fresh.requests.length, 2);
        fresh.c.packageFilter.value = fresh.c.currentPackageFilter = "";
        await fresh.c.renderFilteredBundles();
        assert.equal(fresh.c.filteredBundles[0].bundle_count, 163);
        assert.deepEqual(fresh.requests.slice(2).map(page => page.length), [80,80,1]);
        fresh.c.currentFilter = "latest";
        await fresh.c.renderFilteredBundles();
        assert.deepEqual(fresh.c.filteredBundles[0].bundles.map(row => row.bundle_id), [latest]);
    } finally { f.sqlite.close(); }
});

test("Apps All reads a large release index once without replacing full bundle summaries", async t => {
    const { d1Fixture } = await import("./d1-fixture.js");
    const f = d1Fixture();
    t.after(() => f.sqlite.close());
    const ids = Array.from({length:24000}, (_, i) => i.toString(16).padStart(24, "0"));
    const apps = [{package_name:"com.video", app_name:"Video", bundles:ids.map(bundle_id =>
        ({bundle_id, versions:["1"], patch_count:1}))}];
    const {c, requests, opened} = await appView(f, apps);
    const {catalog} = c, source = c.summaries[0].source;
    const columns = ["id", "source_id", "availability", "bundle_type", "version", "is_prerelease", "download_url", "metadata_status"];
    const rows = ids.map((id,i) => [id, source.id, null, "ReVanced:v21", String(i), i%2===0, "https://example.test/"+id, "verified"]);
    catalog.manifest.files["graphql-bundles.json"] = {};
    catalog.manifest.files["patch-statistics.json"] = {};
    catalog.loaded.set("patch-statistics.json", Promise.resolve({public_index_version:1}));
    catalog.loaded.set("sources.json", Promise.resolve([source]));
    catalog.loaded.set("graphql-bundles.json", Promise.resolve({columns,rows}));
    let pages = 0;
    catalog.bundlePages = async () => { pages++; return []; };
    await c.restoreNavigation({tab:"apps", browse:{release:"all"}, detail:{kind:"app",package:"com.video"}});
    assert.equal(pages, 0);
    assert.equal(c.filteredBundles[0].bundle_count, ids.length);
    assert.deepEqual(opened, [ids]);
    assert.equal(c.summaries.length, 2);
    assert.equal(c.eligibleAppBundles().find(row => row.id === ids[0]).download_url, "https://example.test/"+ids[0]);
    for (const release of ["release", "prerelease", "latest", "all"]) {
        c.currentFilter = release;
        await c.renderFilteredBundles();
        assert.equal(c.filteredBundles[0]?.bundle_count ?? 0, release === "latest" ? 0 : release === "all" ? ids.length : ids.length / 2);
    }
    assert.equal(pages, 0);
    assert.equal(requests.length, 1);

    const attempts = [];
    catalog.historyBundles = async url => { attempts.push(url); throw new TypeError("offline"); };
    await c.selectSource(source.url);
    assert.deepEqual(attempts, [source.url]);
    assert.equal(c.historyRetry.hidden, false);
    assert.equal(c.filteredBundles[0]?.bundle_count, ids.length);
    assert.ok(c.bundleTypeFilter.options.some(option => option.value === "ReVanced:v21"));
    assert.equal(c.summaries.length, 2);
    assert.ok(c.sourceVersions.every(row => !catalog.appReleaseIndex.has(row.id)));
    await c.restoreNavigation({tab:"apps", browse:{source:source.url, release:"all"}, detail:{kind:"app",package:"com.video"}});
    assert.deepEqual(opened[1], ids);

    const clickRelease = release => c.filterButtons.find(button => button.dataset.filter === release).click();
    const hasHistoricalType = () => c.bundleTypeFilter.options.some(option => option.value === "ReVanced:v21");
    await c.selectSource("");
    clickRelease("latest");
    await c.selectSource(source.url);
    assert.equal(c.currentFilter, "latest");
    assert.equal(hasHistoricalType(), false);
    clickRelease("all");
    assert.equal(hasHistoricalType(), true);
    clickRelease("latest");
    assert.equal(hasHistoricalType(), false);
});

test("Apps All rejects truncated scalar rows before accepting release metadata", async () => {
    const catalog = new ApiCatalog("https://api.test");
    const index = "graphql-bundles.json", stats = "patch-statistics.json";
    catalog.manifest = {files:{[index]:{}, [stats]:{}, "sources.json":{}}};
    catalog.loaded.set(stats, Promise.resolve({public_index_version:1}));
    catalog.loaded.set("sources.json", Promise.resolve([{id:"source"}]));
    catalog.loaded.set(index, Promise.resolve({columns:["id", "legacy_id", "source_id", "availability",
        "bundle_type", "version", "is_prerelease", "download_url", "metadata_status"], rows:[["a", 1, "source"]]}));
    await assert.rejects(catalog.appHistoryIndex(), /Invalid bundle index/);
});

test("Apps All checks public patch links when statistics stay offline after D1 fallback", async t => {
    const { d1Fixture } = await import("./d1-fixture.js");
    const f = d1Fixture();
    t.after(() => f.sqlite.close());
    const ids = Array.from({length:81}, (_, i) => i.toString(16).padStart(24, "0"));
    const {c} = await appView(f, [{package_name:"com.video", app_name:"Video",
        bundles:ids.map(bundle_id => ({bundle_id, versions:["1"], patch_count:1}))}]);
    const {catalog} = c;
    catalog.snapshotBase = new URL(catalog.base);
    const stats = "patch-statistics.json", postings = "patch-bundle-index.json";
    Object.assign(catalog.manifest.files, {"graphql-bundles.json":{}, [stats]:{}, [postings]:{}});
    catalog.loaded.set(postings, Promise.resolve({[ids[0]]:["patches/0.json"]}));
    catalog.loaded.set("patches/0.json", Promise.resolve([{bundle_id:ids[0], name:"Public",
        packages:[{name:"com.video", versions:["2"]}]}]));
    let failures = 0;
    catalog.fetcher = async url => {
        assert.ok(url.pathname.endsWith(stats));
        failures++;
        return new Response(null, {status:503});
    };
    const pages = [];
    catalog.bundlePages = async (_, batch) => {
        pages.push(batch.length);
        return batch.map(id => ({...c.summaries[0], id, bundle_type:"Morphe:V1", is_latest:false}));
    };
    await c.restoreNavigation({tab:"apps", browse:{release:"all"}});
    assert.ok(failures > 0);
    assert.deepEqual(pages, [80, 1]);
    assert.equal(c.filteredBundles.length, 1, c.status.textContent);
    assert.equal(c.filteredBundles[0].bundle_count, 1);
    assert.deepEqual(c.filteredBundles[0].versions, ["2"]);
});

test("Apps All rejects Worker snapshot errors and malformed indexes instead of paging D1", async () => {
    const name = "graphql-bundles.json";
    const malformed = JSON.stringify({columns:[], rows:null});
    const bytes = new TextEncoder().encode(malformed);
    const sha256 = Buffer.from(await crypto.subtle.digest("SHA-256", bytes)).toString("hex");
    const stats = "patch-statistics.json";
    for (const code of ["GENERATION_MISMATCH", "CATALOG_UNAVAILABLE", "malformed", "R2_UNAVAILABLE"]) {
        const catalog = new ApiCatalog("https://api.test");
        catalog.snapshotBase = new URL(catalog.base);
        catalog.manifest = {snapshot:"snapshots/test", files:{[name]:{bytes:bytes.length, sha256},
            [stats]:{}, "sources.json":{}}};
        catalog.loaded.set(stats, Promise.resolve({public_index_version:1}));
        catalog.loaded.set("sources.json", Promise.resolve([]));
        let reads = 0;
        catalog.fetcher = async () => {
            reads++;
            return code === "malformed" ? new Response(malformed) : Response.json({code}, {status:503});
        };
        if (code === "R2_UNAVAILABLE") assert.equal(await catalog.appHistoryIndex(), null);
        else if (code === "malformed") await assert.rejects(catalog.appHistoryIndex(), /Invalid bundle index/);
        else await assert.rejects(catalog.appHistoryIndex(), error =>
            error.status === 503 && error.generationUnavailable === (code === "GENERATION_MISMATCH"), code);
        assert.equal(reads, 1);
    }
});

test("Apps All falls back to ID pages only for unavailable index transport", async t => {
    const { d1Fixture } = await import("./d1-fixture.js");
    const f = d1Fixture();
    t.after(() => f.sqlite.close());
    const ids = Array.from({length:81}, (_, i) => i.toString(16).padStart(24, "0"));
    const {c} = await appView(f, [{package_name:"com.video", app_name:"Video",
        bundles:ids.map(bundle_id => ({bundle_id, versions:["1"], patch_count:1}))}]);
    const {catalog} = c;
    catalog.snapshotBase = new URL("https://api.test/catalog/data/");
    catalog.manifest.files["graphql-bundles.json"] = {bytes:2, sha256:"0".repeat(64)};
    catalog.manifest.files["patch-statistics.json"] = {};
    catalog.loaded.set("patch-statistics.json", Promise.resolve({public_index_version:1}));
    catalog.loaded.set("sources.json", Promise.resolve([c.summaries[0].source]));
    const pages = [];
    catalog.bundlePages = async (_, batch) => {
        pages.push(batch.length);
        return batch.map(id => ({...c.summaries[0], id, is_latest:false}));
    };
    let reads = 0;
    catalog.fetcher = async url => {
        assert.ok(url.pathname.endsWith("/graphql-bundles.json"));
        reads++;
        if (reads === 1) return new Response(null, {status:410});
        if (reads === 2) return new Response("[]");
        if (reads === 3) throw new TypeError("network failure");
        return new Response(null, {status:503});
    };
    await assert.rejects(catalog.appHistoryIndex(), error => error.generationUnavailable === true);
    await assert.rejects(catalog.appHistoryIndex(), /integrity mismatch/);
    assert.equal(await catalog.appHistoryIndex(), null);
    await c.restoreNavigation({tab:"apps", browse:{release:"all"}});
    assert.equal(reads, 4);
    assert.deepEqual(pages, [80, 1]);
    assert.equal(c.filteredBundles[0].bundle_count, ids.length);
});

test("Apps All ignores abandoned indexes and only pages releases absent from the snapshot", async t => {
    const { d1Fixture } = await import("./d1-fixture.js");
    const f = d1Fixture();
    t.after(() => f.sqlite.close());
    const ids = Array.from({length:81}, (_, i) => i.toString(16).padStart(24, "0"));
    const {c} = await appView(f, [{package_name:"com.video", app_name:"Video",
        bundles:ids.map(bundle_id => ({bundle_id, versions:["1"], patch_count:1}))}]);
    const {catalog} = c;
    catalog.manifest.files["graphql-bundles.json"] = {};
    let resume;
    const pending = new Promise(resolve => { resume = resolve; });
    catalog.appHistoryIndex = () => pending;
    const pages = [];
    const row = id => ({...c.summaries[0], id, is_latest:false});
    catalog.bundlePages = async (_, batch) => { pages.push([...batch]); return batch.map(row); };
    const first = c.restoreNavigation({tab:"apps", browse:{release:"all"}});
    await c.restoreNavigation({tab:"apps", browse:{release:"latest"}});
    resume(new Map(ids.slice(1).map(id => [id, row(id)])));
    await first;
    assert.equal(catalog.appReleaseIndex, undefined);
    assert.deepEqual(pages, []);
    await c.restoreNavigation({tab:"apps", browse:{release:"all"}});
    assert.deepEqual(pages, [[ids[0]]]);
    assert.equal(c.filteredBundles[0].bundle_count, ids.length);
});

test("Leaving all-source app history stops further pages and ignores the pending results", async () => {
    const { d1Fixture } = await import("./d1-fixture.js");
    const f = d1Fixture();
    try {
        const refs = Array.from({length:161}, (_, i) => ({bundle_id:i.toString(16).padStart(24,"0"), versions:["1"], patch_count:1}));
        const { c, requests, opened } = await appView(f, [{package_name:"com.video", app_name:"Video", bundles:refs}]);
        await c.restoreNavigation({tab:"apps", browse:{release:"latest"}});
        assert.equal(requests.length, 1);
        let resume, calls = 0;
        const pending = new Promise(resolve => { resume = resolve; });
        c.catalog.fetcher = () => { calls++; return pending; };
        const load = c.restoreNavigation({tab:"apps", browse:{release:"all"}, detail:{kind:"app", package:"com.video"}});
        assert.equal(calls, 1);
        await c.restoreNavigation({tab:"apps", browse:{release:"latest"}});
        resume(Response.json({data:[{...c.summaries[0], id:refs[0].bundle_id, is_latest:false}], total:1}));
        await load;
        assert.equal(calls, 1);
        assert.equal(c.summaries.length, 2);
        assert.deepEqual(opened, []);
    } finally { f.sqlite.close(); }
});
