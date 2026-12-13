'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { getEventListeners } = require('node:events');

function loadSpeedtest(fetch, timers = { setTimeout, clearTimeout }) {
    const node = { addEventListener() {} };
    const context = vm.createContext({
        document: { getElementById: () => node, querySelector: () => node },
        window: timers, fetch, AbortController, DOMException, performance,
        URLSearchParams, console,
    });
    // Exercise the actual browser functions, exposing them only in this test VM.
    const source = fs.readFileSync(path.join(__dirname, '../app/static/js/speedtest.js'), 'utf8');
    vm.runInContext(source.replace(/\}\)\(\);\s*$/, 'globalThis.testApi = { downloadSample, checkHealth, delay };})();'), context);
    return context.testApi;
}

function pendingResponse(signal) {
    return new Response(new ReadableStream({
        start(controller) {
            if (signal.aborted) controller.error(signal.reason);
            else signal.addEventListener('abort', () => controller.error(signal.reason), { once: true });
        },
    }));
}

test('cancel aborts a download after response headers have arrived', async () => {
    let requestSignal;
    const api = loadSpeedtest(async (url, options) => {
        requestSignal = options.signal;
        return pendingResponse(requestSignal);
    });
    const controller = new AbortController();
    const download = api.downloadSample(1, controller.signal, () => {});
    await new Promise(resolve => setImmediate(resolve));
    controller.abort();
    await assert.rejects(download, { name: 'AbortError' });
    assert.equal(requestSignal.aborted, true);
    assert.equal(getEventListeners(controller.signal, 'abort').length, 0);
});

test('deadline covers a stalled response body as well as its headers', async () => {
    const api = loadSpeedtest(async (url, options) => pendingResponse(options.signal), {
        setTimeout: callback => setTimeout(callback, 20), clearTimeout,
    });
    await assert.rejects(api.checkHealth(new AbortController().signal), /응답 시간이 초과/);
});

test('successful download still counts every byte and cleans up listeners', async () => {
    const payload = new Uint8Array(1024);
    const api = loadSpeedtest(async () => new Response(payload));
    const controller = new AbortController();
    const progress = [];
    const result = await api.downloadSample(1, controller.signal, ratio => progress.push(ratio));
    assert.equal(result.bytes, payload.length);
    assert.ok(result.elapsedMs >= 0);
    assert.equal(progress.at(-1), 1024 / (1024 * 1024));
    assert.equal(getEventListeners(controller.signal, 'abort').length, 0);
});

test('cancelled pauses reject immediately and completed pauses remove listeners', async () => {
    const api = loadSpeedtest(async () => new Response('{}'));
    const cancelled = new AbortController();
    cancelled.abort();
    await assert.rejects(api.delay(5000, cancelled.signal), { name: 'AbortError' });
    const active = new AbortController();
    await api.delay(1, active.signal);
    assert.equal(getEventListeners(active.signal, 'abort').length, 0);
});
