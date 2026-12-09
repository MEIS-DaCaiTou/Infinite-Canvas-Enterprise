'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const {webcrypto} = require('node:crypto');
const {File} = require('node:buffer');

const source = fs.readFileSync(path.join(__dirname, '../../static/js/archive-transfer.js'), 'utf8');
const file = new File(['fixture'], 'canvas.zip', {lastModified: 1});
const session = {session_id: 'fixture_session', status: 'uploading', total_chunks: 1, received_chunks: []};
const result = (status, body) => ({status, ok: status >= 200 && status < 300, json: async () => body});

function fixture(fetch) {
    const cancel = {style: {}};
    const box = {
        style: {},
        querySelector: selector => selector === '[data-cancel]' ? cancel : {style: {}},
        remove() {},
    };
    const document = {createElement: () => box, getElementById: () => null, body: {appendChild() {}}};
    const window = {crypto: webcrypto};
    vm.runInNewContext(source, {
        window, document, fetch, TextEncoder, AbortController,
        queueMicrotask, setTimeout: callback => queueMicrotask(callback),
    });
    return {transfer: window.ICEArchiveTransfer, cancel};
}

async function main() {
    for (const [status, code, sequence] of [
        [200, '', ['POST', 'DELETE']],
        [202, '', ['POST', 'DELETE', 'GET']],
        [500, '暂存清理失败', ['POST', 'DELETE']],
    ]) {
        let finishInit;
        const methods = [];
        const {transfer, cancel} = fixture((url, options = {}) => {
            const method = options.method || 'GET';
            methods.push(method);
            if (url.endsWith('/init')) return new Promise(resolve => { finishInit = resolve; });
            if (method === 'DELETE') {
                return result(status, status === 500 ? {error: code} : {status: status === 202 ? 'cancelling' : 'aborted'});
            }
            return result(200, {status: 'aborted'});
        });
        const pending = transfer.importArchiveChunked(file);
        cancel.onclick();
        finishInit(result(200, session));
        if (status === 500) {
            await assert.rejects(pending, /暂存清理失败/);
        } else {
            assert.equal((await pending).status, 'aborted');
        }
        assert.deepEqual(methods, sequence);
    }

    for (const status of ['committing', 'finalizing']) {
        const methods = [];
        const {transfer} = fixture((url, options = {}) => {
            methods.push(options.method || 'GET');
            return url.endsWith('/init') ? result(200, {...session, status}) : result(200, {status: 'completed'});
        });
        assert.equal((await transfer.importArchiveChunked(file)).status, 'completed');
        assert.deepEqual(methods, ['POST', 'GET']);
    }

    let puts = 0;
    const keys = [];
    const {transfer} = fixture((url, options) => {
        if (url.endsWith('/init')) {
            keys.push(options.headers['Idempotency-Key']);
            return result(200, keys.length === 1 ? {...session, status: 'aborted'} : session);
        }
        if (options.method === 'PUT') {
            if (++puts === 1) throw new TypeError('connection dropped');
            return result(200, session);
        }
        return result(200, {status: 'completed'});
    });
    assert.equal((await transfer.importArchiveChunked(file)).status, 'completed');
    assert.equal(puts, 2);
    assert.equal(keys.length, 2);
    assert.notEqual(keys[0], keys[1]);
}

main().catch(error => { console.error(error); process.exitCode = 1; });
