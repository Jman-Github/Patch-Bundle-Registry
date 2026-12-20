import assert from "node:assert/strict";
import test from "node:test";
import { comparePatchLists, wordDiff } from "../../shared/patch-diff.js";

const patch = (name, other = {}) => ({ name, ...other });

test("Release comparison classifies visible patch metadata changes in baseline-to-release order", () => {
    const before = [patch("Old"), patch("Ads", {description:"Hide video advertisements",
        compatiblePackages:[{name:"com.video",versions:["1"]}], options:[{key:"ads",default:false}]}),
        patch("Same")];
    const after = [patch("New"), patch("Ads", {description:"Hide all advertisements",
        compatiblePackages:[{name:"com.video",versions:["1","2"]}], options:[{key:"ads",default:true}]}),
        patch("Same")];
    const result = comparePatchLists(before, after);
    assert.deepEqual(result.added.map(item => item.name), ["New"]);
    assert.deepEqual(result.removed.map(item => item.name), ["Old"]);
    assert.deepEqual(result.changed.map(item => [item.before.name, item.fields]),
        [["Ads", ["description", "compatibility", "options"]]]);
    assert.deepEqual(comparePatchLists(after, before).added.map(item => item.name), ["Old"]);
});

test("Reordered patch metadata and app display-name changes leave the diff empty", () => {
    const before = patch("Ads", {
        compatiblePackages:[{name:"com.music",appName:"Music",versions:["2","1"]},{name:"com.video",versions:[]}],
        options:[{key:"color", values:{red:1,blue:2}},{key:"enabled", default:true}]
    });
    const after = patch("Ads", {
        compatiblePackages:[{name:"com.video",versions:[]},{name:"com.music",appName:"New app label",versions:["1","2"]}],
        options:[{default:true,key:"enabled"},{values:{blue:2,red:1},key:"color"}]
    });
    assert.deepEqual(comparePatchLists([before],[after]), { added:[], removed:[], changed:[] });
});

test("Repeated entries for an app compare by the versions they support", () => {
    const versions = (...lists) => patch("Ads", {
        compatiblePackages: lists.map(versions => ({name: "com.video", versions}))
    });
    const split = versions(["1"], ["2", "1"]);
    assert.deepEqual(comparePatchLists([split], [versions(["2", "1"])]).changed, []);
    assert.deepEqual(comparePatchLists([versions(["1"], [])], [versions([], ["1"])]).changed, []);
    assert.deepEqual(comparePatchLists([versions(["1"], [])], [versions([])]).changed[0].fields, ["compatibility"]);
    assert.deepEqual(comparePatchLists([split], [versions(["1"])]).changed[0].fields, ["compatibility"]);
});

test("Release comparison includes default selection and dependency changes", () => {
    const before = patch("Ads", {use: false, dependencies: ["Core", "Video"]});
    const reordered = patch("Ads", {use: false, dependencies: ["Video", " Core ", "Core"]});
    assert.deepEqual(comparePatchLists([before], [reordered]).changed, []);
    const after = patch("Ads", {use: true, dependencies: ["Core"], category: "Privacy"});
    assert.deepEqual(comparePatchLists([before], [after]).changed, [
        {before, after, fields: ["use", "dependencies", "category"]}
    ]);
});

test("Duplicate names with distinct package targets keep their own changes", () => {
    const variant = (name, description) => patch("Ads", {compatiblePackages: [{name}], description});
    const video = variant("com.video", "Old video"), music = variant("com.music", "Old music");
    const video2 = variant("com.video", "New video"), music2 = variant("com.music", "New music");
    assert.deepEqual(comparePatchLists([video, music], [music2, video2]), {
        added: [], removed: [], changed: [
            {before: video, after: video2, fields: ["description"]},
            {before: music, after: music2, fields: ["description"]}
        ]
    });
});

test("An unchanged sibling does not pair variants for different apps", () => {
    const variant = name => patch("Ads", {compatiblePackages: [{name}]});
    const music = variant("com.music"), video = variant("com.video"), news = variant("com.news");
    assert.deepEqual(comparePatchLists([music, video], [news, music]), {
        added: [news], removed: [video], changed: []
    });
});

test("Source indentation changes alone do not change a patch description", () => {
    const before = patch("Logo", {description:"\n    Choose a file.\n\n    - logo.png\n- mask.png\n"});
    const after = patch("Logo", {description:"Choose a file.\n\n- logo.png\n- mask.png"});
    assert.deepEqual(comparePatchLists([before],[after]), {added:[], removed:[], changed:[]});
});

test("Option descriptions only change the diff when their displayed text changes", () => {
    const make = description => patch("Logo", {options:[{key:"logo",description}]});
    const before = make("\r\n    Choose a file.\r\n\r\n    - logo.png\r\n- mask.png\r\n");
    const after = make("Choose a file.\n\n- logo.png\n- mask.png");
    assert.deepEqual(comparePatchLists([before],[after]), {added:[], removed:[], changed:[]});
    const edited = make("Choose a folder.");
    assert.deepEqual(comparePatchLists([after],[edited]).changed[0].fields, ["options"]);
});

test("A new key matching the existing option name does not change a release", () => {
    const option = {name: "versionCode", type: "kotlin.String", required: true, default: "2147483647",
        values: {Highest: "2147483647", Lowest: "1"}};
    const withOption = value => patch("Change version code", {options: [value]});
    const before = withOption(option);
    const keyed = Object.freeze({...option, key: "versionCode"});
    const after = withOption(keyed);
    const unchanged = {added: [], removed: [], changed: []};
    assert.deepEqual(comparePatchLists([before], [after]), unchanged);
    assert.deepEqual(comparePatchLists([after], [before]), unchanged);
    for (const edit of [{key: "other"}, {name: "renamed"}, {title: "Version code"},
        {type: "kotlin.Int"}, {default: "1"}]) {
        const edited = withOption({...keyed, ...edit});
        assert.deepEqual(comparePatchLists([after], [edited]).changed, [{before: after, after: edited, fields: ["options"]}]);
    }
});

test("Option comparison ignores invalid entries and blank descriptions", () => {
    const option = {key:"logo",title:"Logo",default:null};
    const before = patch("Logo", {options:[option]});
    const after = patch("Logo", {options:[null, [], {...option, description:" \r\n  "}]});
    assert.deepEqual(comparePatchLists([before],[after]), {added:[], removed:[], changed:[]});
    const empty = patch("Logo");
    assert.deepEqual(comparePatchLists([empty],[patch("Logo", {options:{}})]),
        {added:[], removed:[], changed:[]});
});

test("A display-name change keeps the patch paired by its original identifier", () => {
    const before = patch("internalName", {display_name:"Old label"});
    const after = patch("internalName", {display_name:"New label"});
    assert.deepEqual(comparePatchLists([before],[after]), {
        added:[], removed:[], changed:[{before, after, fields:["name"]}]
    });
});

test("Duplicate patch names are matched by identical metadata before pairing changes", () => {
    const same = patch("Ads", {description:"Identical"});
    const old = patch("Ads", {description:"Previous"});
    const next = patch("Ads", {description:"Current"});
    assert.deepEqual(comparePatchLists([same,old],[next,same]), {
        added:[], removed:[], changed:[{before:old, after:next, fields:["description"]}]
    });
    const result = comparePatchLists([same,old],[next,patch("Ads", {description:"New"})]);
    assert.equal(result.changed.length, 0);
    assert.equal(result.removed.length, 2);
    assert.equal(result.added.length, 2);
});

test("Word differences retain original text and highlight only the words that changed", () => {
    const before = "Hide video ads\n  everywhere";
    const after = "Hide player ads\n  everywhere";
    const diff = wordDiff(before, after);
    assert.equal(diff.filter(item => item.kind !== "added").map(item => item.text).join(""), before);
    assert.equal(diff.filter(item => item.kind !== "removed").map(item => item.text).join(""), after);
    assert.deepEqual(diff.filter(item => item.kind !== "same").map(item => item.text), ["video ", "player "]);
    const long = "a ".repeat(500);
    assert.deepEqual(wordDiff(long, long + "b"), [{kind:"same", text:long}, {kind:"added", text:"b"}]);
    assert.deepEqual(wordDiff(long + "old " + long, long + "new " + long), [
        {kind:"same", text:long}, {kind:"removed", text:"old "},
        {kind:"added", text:"new "}, {kind:"same", text:long}
    ]);
    assert.deepEqual(wordDiff(long, "z ".repeat(500)).map(item => item.kind), ["removed", "added"]);
});

test("Unpaired patch names skip metadata and keep sorted results", () => {
    const lone = { name:"Z", get options(){assert.fail("unpaired options");} };
    const list = [lone,patch("A")];
    assert.deepEqual(comparePatchLists([],list).added.map(p=>p.name), ["A","Z"]);
    assert.deepEqual(comparePatchLists(list,[patch("Other")]).removed.map(p=>p.name), ["A","Z"]);
    assert.equal(list[0],lone);
});
