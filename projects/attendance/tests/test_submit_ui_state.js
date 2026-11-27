const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

function app() {
  const elements = {};
  const context = vm.createContext({
    window: { location: { protocol: 'http:', search: '' } },
    document: { readyState: 'loading', addEventListener() {}, getElementById(id) {
      return elements[id] ||= {focus() {}};
    } },
    console, URLSearchParams, elements,
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../app.js'), 'utf8'), context);
  vm.runInContext(`
    renderCourses = () => {};
    clearBatchFailures = () => {};
    recordSubmission = () => { globalThis.recorded = true; };
    buildRosterConfirm = () => '';
    openConfirm = (options) => { globalThis.action = options.action; };
    state.courses = [{key: 'c1', done: false, total: 1}];
    state.rosters.set('c1', { students: [{id: 's1', present: true}], meta: {} });
  `, context);
  return context;
}

test('unverified single submit stays pending with no completion record', async () => {
  const context = app();
  vm.runInContext(`api = async () => ({ok: true, verified: false}); submitRoster(0);`, context);
  const message = await context.action();
  assert.equal(vm.runInContext('state.courses[0].done', context), false);
  assert.match(message, /待确认|尚未确认/);
  assert.equal(context.recorded, undefined);
});

test('batch pending results remain pending after refresh without success record or failure retry', async () => {
  const context = app();
  vm.runInContext(`
    showToast = (message) => { globalThis.toast = message; };
    showBatchFailures = () => { globalThis.failureRetry = true; };
    api = async () => ({courses: [{key:'c1', done:false, total:1}]});
    globalThis.job = {pending:1, failed:0, succeeded:0, items:[{key:'c1', state:'pending'}]};
  `, context);
  await vm.runInContext('handleBatchFinished(job, state.courses, false)', context);
  assert.equal(vm.runInContext('state.courses[0].pendingVerification', context), true);
  assert.equal(vm.runInContext('progressStatusLabel(job.items[0])', context), '待确认');
  assert.equal(context.recorded, undefined);
  assert.equal(context.failureRetry, undefined);
  assert.match(context.toast, /待确认/);
  vm.runInContext('setProgressFinished(job)', context);
  assert.match(context.elements.progressTitle.textContent, /待确认/);
});

test('refresh discards obsolete roster and pending response before displaying current state', async () => {
  const context = app();
  vm.runInContext(`api = async () => ({courses: [{key:'c1', done:true}]});`, context);
  await vm.runInContext('loadCourses()', context);
  assert.equal(vm.runInContext('state.rosters.size', context), 0);
  assert.equal(vm.runInContext('state.courses[0].done', context), true);
});

test('refresh keeps unconfirmed course locked while upstream still reports unfinished', async () => {
  const context = app();
  vm.runInContext(`
    state.courses[0].pendingVerification = true;
    api = async () => ({courses: [{key:'c1', done:false, total:1}]});
  `, context);
  await vm.runInContext('loadCourses()', context);
  assert.equal(vm.runInContext('state.courses[0].pendingVerification', context), true);
  assert.equal(vm.runInContext('isPending(state.courses[0])', context), false);
  assert.equal(vm.runInContext('statusOf(state.courses[0]).label', context), '提交待确认');
});
