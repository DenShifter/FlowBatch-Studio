// Runs the real chrome_extension/service_worker.js in a sandbox with fake chrome.* APIs and a fake local server.
// Usage: node extension_navigation_harness.js <service_worker.js> <scenario.json>
const fs = require("fs");
const vm = require("vm");

const [swPath, scenarioJson] = process.argv.slice(2);
const scenario = JSON.parse(scenarioJson);
const BASE = "http://127.0.0.1:8765";

const tabs = [];
let nextTabId = 1;
const acks = [];
const storageSession = {};
const storageLocal = { flowbatchServerBaseUrl: BASE };
const server = { navigation: { target: null, url: null, seq: 0 } };
const flags = { failCreate: false, createdCount: 0 };
const warnings = [];

function matches(url, pattern) {
  const source = pattern.split("*").map(part => part.replace(/[.+?^${}()|[\]\\]/g, "\\$&")).join(".*");
  return new RegExp(`^${source}$`).test(url);
}

const chrome = {
  runtime: { onMessage: { addListener() {} } },
  alarms: { create() {}, onAlarm: { addListener() {} } },
  storage: {
    local: {
      get: async key => ({ [key]: storageLocal[key] }),
      set: async values => { Object.assign(storageLocal, values); },
      remove: async key => { delete storageLocal[key]; }
    },
    session: {
      get: async key => ({ [key]: storageSession[key] }),
      set: async values => { Object.assign(storageSession, values); }
    }
  },
  tabs: {
    query: async info => {
      const patterns = [].concat(info.url || []);
      return tabs.filter(tab => patterns.some(p => matches(tab.url, p))).map(tab => ({ ...tab }));
    },
    create: async info => {
      if (flags.failCreate) throw new Error("tabs.create refused");
      const tab = { id: nextTabId++, windowId: 1, url: info.url, active: Boolean(info.active) };
      if (tab.active) tabs.forEach(item => { item.active = false; });
      tabs.push(tab);
      flags.createdCount += 1;
      return { ...tab };
    },
    update: async (id, props) => {
      const tab = tabs.find(item => item.id === id);
      if (props.url) tab.url = props.url;
      if (props.active) { tabs.forEach(item => { item.active = false; }); tab.active = true; }
      return { ...tab };
    }
  },
  windows: { update: async () => ({}) }
};

const fetch = async (url, options = {}) => {
  const path = url.slice(BASE.length);
  let body;
  if (path === "/api/pipeline/navigation") {
    body = { ok: true, navigation: server.navigation };
  } else if (path === "/api/pipeline/ack") {
    const seq = JSON.parse(options.body).seq;
    acks.push(seq);
    body = { ok: true, seq };
  } else {
    body = { ok: false, error: `unexpected ${path}` };
  }
  return { ok: body.ok, status: 200, json: async () => body };
};

const context = {
  chrome, fetch, importScripts() {}, AbortController, URL, Number, String, Promise, JSON, Date,
  setTimeout, clearTimeout,
  console: { log() {}, warn: (...args) => warnings.push(args.map(item => String(item && item.message || item)).join(" ")) }
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(swPath, "utf8"), context);
const kick = vm.runInContext("kickPipelineNavigation", context);

(async () => {
  const results = [];
  for (const step of scenario) {
    if (step.server) server.navigation = step.server;
    if (step.failCreate !== undefined) flags.failCreate = step.failCreate;
    if (step.close) {
      for (let index = tabs.length - 1; index >= 0; index -= 1) {
        if (tabs[index].url.includes(step.close)) tabs.splice(index, 1);
      }
    }
    const warningsBefore = warnings.length;
    const createdBefore = flags.createdCount;
    const acksBefore = acks.length;
    let error = "";
    try {
      await kick();
    } catch (exc) {
      error = String(exc && exc.message || exc);
    }
    results.push({
      tabs: tabs.map(tab => ({ url: tab.url, active: tab.active })),
      created: flags.createdCount - createdBefore,
      newAcks: acks.slice(acksBefore),
      warnings: warnings.slice(warningsBefore),
      error
    });
  }
  process.stdout.write(JSON.stringify(results));
})();
