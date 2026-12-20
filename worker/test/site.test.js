import test from "node:test";
import { importFormatAction } from "../../shared/actions.js";
import { bundleImages, bundleImportPath, releaseTimestamp, reseamNativeImportPath } from "../../shared/catalog.js";
import assert from "node:assert/strict";
import {
  latestReleaseIds, catalogStats, historicalCatalogStats, patchMatchesSearch, repositoryNames, matchesReleaseFilter, countLabel
} from "../../shared/site.js";

test("Latest selects one overall release per source without changing category latest", () => {
  const bundles = [
    { id: "stable", source_id: "a", is_latest: true, created_at: "2026-10-08T00:00:00Z" },
    { id: "preview", source_id: "a", is_latest: true, is_prerelease: true, created_at: "2026-10-09T00:00:00Z" },
    { id: "old", source_id: "a", is_latest: false, created_at: "2026-10-01T00:00:00Z" },
    { id: "other", source_id: "b", is_latest: true, created_at: "2026-10-01T00:00:00Z" },
  ];
  assert.deepEqual([...latestReleaseIds(bundles)].sort(), ["other", "preview"]);
  assert.equal(bundles.filter(bundle => bundle.is_latest).length, 3);
  assert.equal(matchesReleaseFilter({ isLatest: true, isPrerelease: true }, "latest"), true);
  assert.equal(matchesReleaseFilter({ isLatest: false, isPrerelease: false }, "latest"), false);
  assert.equal(matchesReleaseFilter({ isLatest: true, isPrerelease: true }, "release"), false);
});

test("Latest uses the latest channel for equal release dates", () => {
  assert.deepEqual([...latestReleaseIds([
    { id: "stable", source_id: "a", is_latest: true, created_at: "2026-10-08", channels: ["stable"] },
    { id: "preview", source_id: "a", is_latest: true, created_at: "2026-10-08", channels: ["latest", "dev"] },
  ])], ["preview"]);
});

test("Statistics count only one newest release per source across history", () => {
  const stats = catalogStats([
    {id:"a1", source_id:"a", is_latest:true, created_at:"2026-01-01", bundle_type:"ReVanced:v21", patch_count:3},
    {id:"a2", source_id:"a", is_latest:true, created_at:"2026-01-02", bundle_type:"Morphe:V1", patch_count:8},
    {id:"a0", source_id:"a", is_latest:false, created_at:"2025-01-01", bundle_type:"ReVanced:v21", patch_count:999},
    {id:"b1", source_id:"b", is_latest:true, created_at:"2026-01-01", bundle_type:"ReVanced:v22", patch_count:5},
    {id:"c1", source_id:"c", is_latest:true, created_at:"2026-01-01", bundle_type:"Reseam", patch_count:4},
  ]);
  assert.deepEqual(stats["All bundles"], {bundles:3, patches:17});
  assert.deepEqual(stats.ReVanced, {bundles:1, patches:5});
  assert.deepEqual(stats.Morphe, {bundles:1, patches:8});
  assert.deepEqual(stats.Reseam, {bundles:1, patches:4});
});

test("Historical statistics count all historical bundle releases and patches across all runtimes", () => {
  const bundles = [
    {id:"a1", source_id:"a", is_latest:true, created_at:"2026-01-01", bundle_type:"ReVanced:v21", patch_count:3},
    {id:"a2", source_id:"a", is_latest:true, created_at:"2026-01-02", bundle_type:"Morphe:V1", patch_count:8},
    {id:"a0", source_id:"a", is_latest:false, created_at:"2025-01-01", bundle_type:"ReVanced:v21", patch_count:999},
    {id:"b1", source_id:"b", is_latest:true, created_at:"2026-01-01", bundle_type:"ReVanced:v22", patch_count:5},
    {id:"c1", source_id:"c", is_latest:true, created_at:"2026-01-01", bundle_type:"Reseam", patch_count:4},
  ];
  assert.deepEqual(historicalCatalogStats(bundles), {bundles: 5, patches: 1019});
  assert.deepEqual(historicalCatalogStats(bundles, { counts: { bundles: 18, patches: 450 } }), {bundles: 18, patches: 450});
  assert.deepEqual(historicalCatalogStats([]), {bundles: 0, patches: 0});
  assert.deepEqual(historicalCatalogStats(null), {bundles: 0, patches: 0});
});

test("Patch search combines names, descriptions, package names, and version fragments", () => {
  const patch = {
    name: "Hide Ads", description: "Remove video advertisements",
    compatiblePackages: [{ name: "com.google.android.youtube", versions: ["19.16.39"] }]
  };
  for (const query of ["hide", "VIDEO", "com.google", "19.16", "youtube 19.16 ads", "  "]) {
    assert.equal(patchMatchesSearch(patch, query), true, query);
  }
  assert.equal(patchMatchesSearch(patch, "youtube 20.0"), false);
  assert.equal(patchMatchesSearch({ name: null, description: null }, "ads"), false);
});

test("Repository labels suppress case-only duplicates and retain actual renames", () => {
  const source = { sourceUrl: "https://github.com/morpheapp/morphe-patches",
    ownerName: "MorpheApp", repoName: "morphe-patches" };
  assert.deepEqual(repositoryNames(source), {
    tracked: "MorpheApp/morphe-patches", renamed: ""
  });
  assert.deepEqual(repositoryNames({ ...source, repoName: "new-patches" }), {tracked:"MorpheApp/new-patches",renamed:""});
  assert.equal(repositoryNames({ sourceUrl: "https://gitlab.com/team/subgroup/patches" }).tracked, "team/subgroup/patches");
});

// Exercise the real card event handlers without a browser or network requests.
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { iconAction, safeExternalUrl } from "../../shared/actions.js";

function cardHarness(bundleType = "ReVanced:v21", overrides = {}, fetchChangelog = async () => "Full release notes") {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  const functionSource = source.slice(source.indexOf("function renderBundle("),
    source.indexOf("\nfunction renderPatch"));
  const cards = [], opened = [], reads = [], markdown = [];

  function element() {
    return Object.assign(new EventTarget(), {
      dataset: {}, hidden: false, isConnected: true, scrollTop: 0, value: "",
      innerHTML: "", textContent: "", attrs: {}, setAttribute(key, value) { this.attrs[key] = value; },
      classList: { toggle() {}, remove() {} },
      hasChildNodes() { return Boolean(this.innerHTML || this.textContent); }
    });
  }

  const document = {
    createElement() {
      const card = element();
      const selectors = [".copy-btn", ...(overrides.description ?
        ["[data-toggle-changelog]", ".changelog-preview", "[data-changelog-preview]", "[data-expand-changelog]"] : [])];
      card.elements = Object.fromEntries(selectors.map(selector => [selector, element()]));
      card.elements[".copy-btn"].textContent = "Copy remote bundle URL";
      card.querySelector = selector => card.elements[selector] || null;
      cards.push(card);
      return card;
    }
  };
  const context = {
    iconAction, importFormatAction, reseamNativeImportPath, safeExternalUrl,
    bindActions() {}, URL, siteConfig:{api:"https://api.test"},
    document, detailsBrowser:{activateCard(card,fn){card.openDetails=fn;},openBundle(...args){opened.push(args);}}, escapeHtml: value => String(value || ""), repositoryNames,
    releaseTagUrl: () => "", bundleTypeLabel: type => type,
    formatDate: () => "", bundleImportPath,
    currentBundleVersion: "", cachedMarkdown: (id, key, value) => { markdown.push(value); return "Rendered: " + value; },
    changelogViews: new Map(), RENDER_CACHE_LIMIT: 500,
    bundleChangelog: bundle => { reads.push(bundle.id); return fetchChangelog(bundle); },
    installAvatarFallback() {}, countLabel,
    setTimeout, clearTimeout
  };
  runInNewContext(functionSource, context);
  const bundle = {
    id: "bundle", sourceUrl: "https://github.com/team/patches", ownerName: "team",
    repoName: "patches", iconUrl: "https://img.test/custom.png",
    ownerAvatarUrl: "https://img.test/owner.png", repoStars: 20,
    version: "1", bundleType, isLatest: true,
    hasPatches: true, patchCount: 2, metadataStatus: "verified", ...overrides
  };
  return {
    opened, bundle, reads, markdown,
    render: () => {
      cards.forEach(card => Object.values(card.elements).forEach(node => { node.isConnected = false; }));
      context.renderBundle(bundle, { appendChild() {} });
      return cards.at(-1);
    }
  };
}

test("Bundle cards open details without an inline patch button or URV warning banner", () => {
  const card = cardHarness().render();
  assert.match(card.innerHTML, /badge-latest[^]*?Latest/);
  assert.match(card.innerHTML, /owner-avatar-link bundle-icon/);
  assert.doesNotMatch(card.innerHTML, /Requires the ReVanced v21 runtime plugin/);
  assert.doesNotMatch(card.innerHTML, /data-toggle-patches|data-patch-search/);
  assert.equal(typeof card.openDetails, "function");
});

test("Reseam cards do not render URV runtime warning", () => {
  const card = cardHarness("Reseam").render();
  assert.doesNotMatch(card.innerHTML, /Requires the Reseam runtime plugin in order to be used in URV/);
  assert.doesNotMatch(card.innerHTML, /Requires the ReVanced v21/);
});

test("Show changelog toggles a lazy inline preview and Expand opens the popup", async () => {
  const harness = cardHarness("Morphe:V1", {description:"Summary notes"});
  const card = harness.render();
  const button = card.elements["[data-toggle-changelog]"];
  const preview = card.elements[".changelog-preview"];
  const content = card.elements["[data-changelog-preview]"];
  assert.equal(preview.hidden, true);
  assert.equal(button.attrs["aria-expanded"], "false");
  assert.equal(harness.reads.length, 0);
  button.dispatchEvent(new Event("click"));
  await new Promise(done => setImmediate(done));
  assert.equal(preview.hidden, false);
  assert.equal(button.attrs["aria-expanded"], "true");
  assert.equal(button.textContent, "Hide changelog");
  assert.equal(content.innerHTML, "Rendered: Full release notes");
  assert.deepEqual(harness.markdown, ["Full release notes"]);
  assert.equal(harness.opened.length, 0);
  card.elements["[data-expand-changelog]"].dispatchEvent(new Event("click"));
  assert.equal(harness.opened[0][0], harness.bundle);
  assert.equal(harness.opened[0][1].section, "changelog");
  button.dispatchEvent(new Event("click"));
  assert.equal(preview.hidden, true);
  assert.equal(button.textContent, "Show changelog");
  button.dispatchEvent(new Event("click"));
  assert.equal(harness.reads.length, 1);
  card.openDetails();
  assert.equal(harness.opened[1][1], undefined);
});

test("Inline changelog preserves expansion and scroll across virtualized cards", async () => {
  const harness = cardHarness("Morphe:V1", {description:"Release notes"});
  const card = harness.render(), button = card.elements["[data-toggle-changelog]"];
  const content = card.elements["[data-changelog-preview]"];
  button.dispatchEvent(new Event("click"));
  await new Promise(done => setImmediate(done));
  content.scrollTop = 72;
  content.dispatchEvent(new Event("scroll"));
  button.dispatchEvent(new Event("click"));
  content.scrollTop = 0;
  content.dispatchEvent(new Event("scroll"));
  button.dispatchEvent(new Event("click"));
  assert.equal(content.scrollTop, 72);
  const remounted = harness.render();
  const remountedContent = remounted.elements["[data-changelog-preview]"];
  remountedContent.dispatchEvent(new Event("scroll"));
  content.scrollTop = 0;
  content.dispatchEvent(new Event("scroll"));
  await new Promise(done => setImmediate(done));
  assert.equal(remounted.elements[".changelog-preview"].hidden, false);
  assert.equal(remountedContent.scrollTop, 72);
});

test("Inline changelog retries failed loading when reopened", async () => {
  let attempts = 0;
  const harness = cardHarness("Morphe:V1", {description:"Release notes"}, async () => {
    if (++attempts === 1) throw new Error("Temporary failure");
    return "Recovered release notes";
  });
  const card = harness.render(), button = card.elements["[data-toggle-changelog]"];
  const content = card.elements["[data-changelog-preview]"];
  button.dispatchEvent(new Event("click"));
  await new Promise(done => setImmediate(done));
  assert.match(content.textContent, /Unable to load changelog: Temporary failure/);
  button.dispatchEvent(new Event("click"));
  button.dispatchEvent(new Event("click"));
  await new Promise(done => setImmediate(done));
  assert.equal(content.innerHTML, "Rendered: Recovered release notes");
  assert.equal(attempts, 2);
});

test("Bundle cards show app counts and compact labeled actions", () => {
  const card = cardHarness("Morphe:V1",{appCount:1, downloadUrl:"https://repo.test/patches.mpp"}).render();
  assert.match(card.innerHTML,/2 patches · 1 app/);
  assert.match(card.innerHTML,/class="bundle-actions"/);
  assert.match(card.innerHTML,/<a[^>]+href="https:\/\/repo\.test\/patches\.mpp"[^>]+aria-label="Download bundle"/);
  assert.doesNotMatch(cardHarness("Morphe:V1").render().innerHTML,/aria-label="Download bundle"/);
  assert.match(card.innerHTML,/aria-label="Copy remote bundle URL"/);
  assert.doesNotMatch(card.innerHTML,/Explore apps and patch options/);
});

test("Website entrypoint parses cleanly as an ES module", async () => {
  const { execFileSync } = await import("node:child_process");
  const { fileURLToPath } = await import("node:url");
  const appPath = fileURLToPath(new URL("../../web/app.js", import.meta.url));
  execFileSync(process.execPath, ["--check", appPath], { stdio: "pipe" });
});

test("Card import links pin historical releases but follow a channel's current release", () => {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  const context = {bundleImages, currentLatestIds:new Set()};
  runInNewContext(source.slice(source.indexOf("function transformBundle("),
    source.indexOf("async function renderReleaseFeed(")), context);
  for (const is_latest of [false, true]) {
    const row = {id:"a", source:{url:"https://github.com/team/patches"}, bundle_type:"ReSeam:v1",
      version:"v1+beta", is_latest, is_prerelease:true, metadata_status:"verified"};
    const card = cardHarness(row.bundle_type, context.transformBundle(row)).render();
    const links = Array.from(card.innerHTML.matchAll(/data-copy-text="([^"]+)"/g), match => new URL(match[1]));
    assert.deepEqual(links.map(url => url.pathname), ["/api/reseam/bundle", "/api/reseam/patches.json"]);
    for (const url of links) {
      assert.equal(url.searchParams.get("source_url"), row.source.url);
      assert.equal(url.searchParams.get("version"), is_latest ? "latest" : row.version);
      assert.equal(url.searchParams.get("channel"), "prerelease");
    }
  }
  assert.doesNotMatch(cardHarness("reseam:v1").render().innerHTML, /data-copy-text="https:\/\/api\.test\/null"/);
});

test("GraphiQL preview sends HTTP to the preview proxy but subscriptions to the WebSocket API", () => {
  const page = readFileSync(new URL("../../web/graphiql/index.html", import.meta.url), "utf8");
  const code = page.slice(page.indexOf("const config = await response.json();") + "const config = await response.json();".length,
    page.indexOf("const sharedQuery ="));
  const config = {api:"https://api.test", explorer_api:"http://localhost:8790"};
  const fetcher = runInNewContext(code + "fetcher", {config, URL, GraphiQL:{createFetcher:options => options}});
  assert.equal(fetcher.url, "http://localhost:8790/v1/graphql");
  assert.equal(fetcher.subscriptionUrl, "wss://api.test/v1/graphql");
});

test("Latest stats reuse selected ids and compare each contender once", () => {
  let reads = 0;
  const rows = ["2026-02-01", "2026-01-01"].map(date => ({
    source_id:"a", id:date, is_latest:true, get created_at(){ reads++; return date; }, patch_count:2
  }));
  const latest = latestReleaseIds(rows);
  assert.deepEqual(catalogStats(rows, latest)["All bundles"], {bundles:1,patches:2});
  assert.equal(reads,2);
});

test("Pickers build no cards and a displayed card resolves images once", () => {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  let images = 0, parses = 0;
  const summaries = ["old", "new"].map(id => ({id,version:id,source:{url:"https://example.test/team/video"}}));
  const context = {URL:class extends URL { constructor(value){super(value);parses++;} },summaries,sourceVersions:summaries,currentSourceUrl:"",currentBundleVersion:"",
    currentBundleType:"",currentFilter:"latest",currentLatestIds:new Set(["new"]),matchesReleaseFilter,
    sourceFilter:{replaceChildren(...options){this.options=options;}},bundleVersionFilter:{replaceChildren(...options){this.options=options;}},
    versionPicker:{sync(){}},syncSourceFilter(){},Option:function(label,value){Object.assign(this,{label,value});},
    bundleImages(row){images++;return bundleImages(row);}};
  runInNewContext(source.slice(source.indexOf("function sourceOptionLabel("),source.indexOf("async function renderReleaseFeed(")) +
    source.slice(source.indexOf("function sourceName("),source.indexOf("function releaseTagUrl(")),context);
  context.populateSourceOptions();
  context.populateVersionOptions();
  assert.deepEqual(context.sourceFilter.options.map(o=>o.label),["All sources","team / video"]);
  assert.deepEqual(context.bundleVersionFilter.options.map(o=>o.value),["","new"]);
  assert.equal(images,0);
  assert.equal(parses,1);
  context.summaries=[...summaries,{source:{url:"https://mirror.test/team/video"}}];
  context.populateSourceOptions();
  assert.deepEqual(context.sourceFilter.options.map(o=>o.label),["All sources","team / video (example.test)","team / video (mirror.test)"]);
  assert.equal(context.sourceOptionLabel({sourceUrl:"bad",ownerName:"team",repoName:"repo"}),"team / repo");
  assert.equal(context.sourceOptionLabel({sourceUrl:"https://host/group/team/name%20here/"}),"group/team / name%20here");
  context.transformBundle(summaries[1]);
  assert.equal(images,1);
});

test("Repository labels skip parsing when publisher names are complete", () => {
  let reads=0;
  const bundle={ownerName:"team",repoName:"video",get sourceUrl(){reads++;return "https://host/old/repo";}};
  assert.equal(repositoryNames(bundle).tracked,"team/video");
  assert.equal(reads,0);
  bundle.repoName="";
  assert.equal(repositoryNames(bundle).tracked,"old/repo");
  assert.equal(reads,1);
});

test("Empty patch searches skip patch text", () => {
  assert(patchMatchesSearch({get name(){assert.fail("idle text read");}},"  "));
});

test("Browse skips idle text, prepares one package matcher and stops after an accepted row", async () => {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  const {packageQueryMatcher} = await import("../../shared/catalog.js");
  let checks=0, prepared=0, text=0;
  const row = {bundle_id:"bundle",id:"a",packages:[{name:"com.video",versions:["1"]}]};
  const context = {currentTab:"bundles",currentSearchQuery:"",currentPackageFilter:"",currentSourceUrl:"",
    currentBundleVersion:"",currentBundleType:"",currentFilter:"all",searchSequence:0,filteredBundles:[],
    allBundles:[{id:"bundle",description:{toString(){text++;return "text";}}}],status:{},resetFilters:{},searchRetry:{},
    saveBrowsePreferences(){},setupVirtualizer(){},resetResultsScroll(){},updateStatus(){},matchesReleaseFilter,
    packageQueryMatcher(q){
      prepared++;
      const matches=packageQueryMatcher(q);
      return (...args)=>{checks++;return matches(...args);};
    },
    catalog:{preparePatchRows:()=>async()=>({rows:[{...row,packages:[{name:"wrong",versions:[]}]},row,row,{...row,id:"b"}],next_cursor:null})}};
  runInNewContext(source.slice(source.indexOf("async function renderFilteredBundles("),source.indexOf("function renderFilteredApps(")),context);
  await context.renderFilteredBundles();
  assert.equal(text,0);
  context.currentPackageFilter="com.video@1";
  await context.renderFilteredBundles();
  assert.deepEqual(context.filteredBundles,context.allBundles);
  assert.equal(context.filteredBundles[0],context.allBundles[0]);
  assert.equal(prepared,1);
  assert.equal(checks,2);
  assert.equal(text,0);
});

test("Grid setup reads width once and uses the same column count for row grouping", () => {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  let widths = 0, slices = 0;
  const cards = [1,2,3,4,5], rendered = [];
  cards.slice = (...args) => { slices++; return Array.prototype.slice.call(cards,...args); };
  const context = {ROW_GAP:16,MIN_COLUMN_WIDTH:380,window:{scrollY:0},cards,currentTab:"bundles",
    document:{createElement:()=>({style:{},dataset:{}})},renderBundle(card){rendered.push(card);},
    results:{classList:{contains:()=>true},get clientWidth(){widths++;return 800;}},
    track:{replaceChildren(){},insertBefore(){},style:{},getBoundingClientRect:()=>({top:0})},
    Virtualizer:class {
      constructor(options){this.options=options;assert.equal(options.count,3);}
      _willUpdate(){} getVirtualItems(){return [{index:1,start:10},{index:2,start:20}];}
      getTotalSize(){return 30;} measureElement(){} scrollToIndex(index){assert.equal(index,2);}
    },
    measureElement(){},observeWindowRect(){},observeWindowOffset(){},windowScroll(){}};
  runInNewContext(source.slice(source.indexOf("let filteredBundles ="),source.indexOf("const browsePreferences =")) +
    "filteredBundles=cards;setupVirtualizer(10);",context);
  assert.equal(widths,1);
  assert.deepEqual(rendered,[3,4,5]);
  assert.equal(slices,0);
});

test("Release dates follow timezone changes without reloading the page", () => {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  const context = {releaseTimestamp};
  runInNewContext(source.slice(source.indexOf("let cardDateFormat;")),context);
  const original = process.env.TZ;
  try {
    const midnight = "2020-01-01T00:15:00Z";
    process.env.TZ = "UTC";
    assert.equal(context.formatDate(midnight),"Jan 1, 2020");
    process.env.TZ = "America/New_York";
    assert.equal(context.formatDate(midnight),"Dec 31, 2019");
    process.env.TZ = "Asia/Tokyo";
    assert.equal(context.formatDate("2020-02-28T18:30:00Z"),"Feb 29, 2020");
  } finally {
    if (original === undefined) delete process.env.TZ;
    else process.env.TZ = original;
  }
});

test("Repeated statistic updates keep one animation and skip unchanged rounded values", () => {
  const source = readFileSync(new URL("../../web/app.js", import.meta.url), "utf8");
  const frames = [], writes = [];
  const element = {classList:{add(){},remove(){}},set textContent(text){writes.push(text);}};
  const context = {requestAnimationFrame(fn){return frames.push(fn);},performance:{now:()=>0},setTimeout(){}};
  runInNewContext(source.slice(source.indexOf("function animateStatNumber("),source.indexOf("function updateStatus(")),context);
  context.animateStatNumber(element,1);
  context.animateStatNumber(element,1);
  assert.equal(frames.length,1);
  for (const time of [0,1,1200]) frames.shift()(time);
  assert.deepEqual(writes,["0","1"]);
});
