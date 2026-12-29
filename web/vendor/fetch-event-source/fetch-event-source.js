var __rest = (this && this.__rest) || function (s, e) {
    var t = {};
    for (var p in s) if (Object.prototype.hasOwnProperty.call(s, p) && e.indexOf(p) < 0)
        t[p] = s[p];
    if (s != null && typeof Object.getOwnPropertySymbols === "function")
        for (var i = 0, p = Object.getOwnPropertySymbols(s); i < p.length; i++) {
            if (e.indexOf(p[i]) < 0 && Object.prototype.propertyIsEnumerable.call(s, p[i]))
                t[p[i]] = s[p[i]];
        }
    return t;
};
import { getBytes, getLines, getMessages } from './parse.js';
export const EventStreamContentType = 'text/event-stream';
const DefaultRetryInterval = 1000;
const LastEventId = 'last-event-id';
export function fetchEventSource(input, _a) {
    var { signal: inputSignal, headers: inputHeaders, onopen: inputOnOpen, onmessage, onclose, onerror, openWhenHidden, retryIntervalMs: inputRetryIntervalMs, maxRetryIntervalMs, idleTimeoutMs, fetch: inputFetch } = _a, rest = __rest(_a, ["signal", "headers", "onopen", "onmessage", "onclose", "onerror", "openWhenHidden", "retryIntervalMs", "maxRetryIntervalMs", "idleTimeoutMs", "fetch"]);
    // if the input signal is already aborted, don't make any requests to begin with:
    if (inputSignal === null || inputSignal === void 0 ? void 0 : inputSignal.aborted) {
        return Promise.resolve();
    }
    return new Promise((resolve, reject) => {
        var _a;
        // The last event id observed on the current stream, sent back as the
        // last-event-id header of every next attempt. Three-state: undefined
        // until the server sends its first id (the caller's own header value,
        // if any, passes through unchanged); a non-empty id overrides the
        // caller's value for that field; an EMPTY `id:` field is an explicit
        // reset and clears the header entirely — the caller's stale value must
        // not resurrect after a reset. Tracked separately from the caller's
        // headers: header inputs are normalized fresh per (re)connection (see
        // create), so state has to survive into the new copies:
        let lastEventId;
        // The server-controlled reconnection time, set by `retry:` field
        // values and honored until the server sends a different one:
        let serverRetryInterval;
        // next automatic retry interval for exponential backoff: it grows only
        // while maxRetryIntervalMs is configured, caps there, and resets to
        // the (cap-clamped) base whenever a connection is successfully
        // established:
        const baseRetryInterval = inputRetryIntervalMs !== null && inputRetryIntervalMs !== void 0 ? inputRetryIntervalMs : DefaultRetryInterval;
        // the cap constrains the chosen interval itself, so even a cap lower
        // than the base applies from the FIRST automatic retry on:
        const retryCap = maxRetryIntervalMs !== null && maxRetryIntervalMs !== void 0 ? maxRetryIntervalMs : Number.POSITIVE_INFINITY;
        let backoffNext = Math.min(baseRetryInterval, retryCap);
        let retryTimer = 0;
        let stopReconnecting = false;
        // (re)normalize a header input into a fresh null-prototype working
        // copy with lowercased keys and comma-joined duplicate values,
        // matching the Headers append/combine semantics; the copy (not the
        // caller's input) is then mutated with the last-event-id header of
        // the attempt. We check for a global Headers constructor before
        // using it: schemas such as fetch polyfills may provide fetch
        // without it, and instances from other realms fail instanceof anyway;
        // the null prototype keeps header names like `constructor` or
        // `__proto__` (e.g. from a JSON.parse'd config) stored as plain own
        // properties instead of hitting the prototype chain:
        function normalizeHeaders(input) {
            const copy = Object.create(null);
            const setHeader = (key, value) => {
                key = key.toLowerCase();
                copy[key] = key in copy ? `${copy[key]}, ${value}` : value;
            };
            if (Array.isArray(input)) {
                input.forEach(([key, value]) => setHeader(key, value));
            }
            else if (typeof Headers !== 'undefined' && input instanceof Headers) {
                // Headers#forEach passes (value, key); normalize to (key, value):
                input.forEach((value, key) => setHeader(key, value));
            }
            else if (input && typeof input.forEach === 'function') {
                // duck-typed Headers-like (polyfills, other realms) follow the
                // same Headers#forEach (value, key) contract:
                input.forEach((value, key) => setHeader(key, value));
            }
            else {
                Object.keys(input !== null && input !== void 0 ? input : {}).forEach((key) => setHeader(key, input[key]));
            }
            if (!copy.accept) {
                copy.accept = EventStreamContentType;
            }
            return copy;
        }
        function scheduleRetry(err) {
            globalThis.clearTimeout(retryTimer);
            // explicit, per-error intervals returned from onerror take
            // precedence and are never fed into the backoff; the automatic
            // path also prefers a server-sent `retry:` interval, if the
            // server has sent one:
            let explicit;
            try {
                // onerror may return void (the callback equivalent of leaving
                // the automatic path); fold that into the interval union:
                explicit = onerror === null || onerror === void 0 ? void 0 : onerror(err);
            }
            catch (onerrorErr) {
                // an onerror that throws means we should not retry anymore:
                dispose();
                reject(onerrorErr);
                return;
            }
            if (inputSignal === null || inputSignal === void 0 ? void 0 : inputSignal.aborted) {
                // the caller aborted while INSIDE this onerror call (the
                // documented close mechanism): onAbort already resolved the
                // promise — arming a timer here would only spawn connections
                // nobody is listening to:
                return;
            }
            const interval = explicit === undefined || explicit === null
                ? (serverRetryInterval !== null && serverRetryInterval !== void 0 ? serverRetryInterval : backoffNext)
                : explicit;
            retryTimer = globalThis.setTimeout(create, interval);
            // only automatic retries ramp up, capped at the configured maximum:
            if (explicit == null && maxRetryIntervalMs != null) {
                backoffNext = Math.min(backoffNext * 2, retryCap);
            }
        }
        let curRequestController;
        function onVisibilityChange() {
            var _a;
            // a retry that would fire while the page goes hidden must wait for
            // the page: cancel it here and let create() run directly on the
            // visible edge. This also stops a stale timer from tearing down
            // the fresh connection that the visible-edge create() just opened:
            globalThis.clearTimeout(retryTimer);
            curRequestController.abort(); // close existing request on every visibility change
            if (!((_a = globalThis.document) === null || _a === void 0 ? void 0 : _a.hidden)) {
                create(); // page is now visible again, recreate request.
            }
        }
        if (!openWhenHidden) {
            (_a = globalThis.document) === null || _a === void 0 ? void 0 : _a.addEventListener('visibilitychange', onVisibilityChange);
        }
        function dispose() {
            var _a;
            (_a = globalThis.document) === null || _a === void 0 ? void 0 : _a.removeEventListener('visibilitychange', onVisibilityChange);
            inputSignal === null || inputSignal === void 0 ? void 0 : inputSignal.removeEventListener('abort', onAbort);
            globalThis.clearTimeout(retryTimer);
            curRequestController.abort();
        }
        // if the incoming signal aborts, dispose resources and resolve:
        function onAbort() {
            dispose();
            resolve(); // don't waste time constructing/logging errors
        }
        inputSignal === null || inputSignal === void 0 ? void 0 : inputSignal.addEventListener('abort', onAbort);
        const fetch = inputFetch !== null && inputFetch !== void 0 ? inputFetch : globalThis.fetch;
        const onopen = inputOnOpen !== null && inputOnOpen !== void 0 ? inputOnOpen : defaultOnOpen;
        async function create() {
            // a caller abort closes the WHOLE operation (including aborts from
            // inside onerror — README: abort IS the close mechanism); the
            // promise is resolved via onAbort, and a connection opened now
            // would have no owner. Bail out instead of trusting an armed
            // retry timer:
            if (inputSignal === null || inputSignal === void 0 ? void 0 : inputSignal.aborted) {
                return;
            }
            // close any previous, errored request before retrying, so it
            // doesn't stay open in the background:
            curRequestController === null || curRequestController === void 0 ? void 0 : curRequestController.abort();
            // capture this attempt's own controller so the error handler below
            // can't be confused by a newer attempt racing ahead of this one:
            const currentController = new AbortController();
            curRequestController = currentController;
            // per-attempt idle-stall machinery: attempt-scoped state dies with
            // its attempt, the fire callback aborts only this attempt's own
            // controller, and the finally-clear below keeps a stale timer from
            // ever firing into a later attempt:
            let idleTimer = 0;
            let idleFired = false;
            const resetIdle = () => {
                // falsy values disable the timer, as do non-finite ones —
                // Infinity would be clamped by setTimeout to ~0/1ms and abort
                // every attempt instantly. A negative value is honored as
                // ~0ms by design (documented):
                if (!idleTimeoutMs || !Number.isFinite(idleTimeoutMs)) {
                    return;
                }
                globalThis.clearTimeout(idleTimer);
                idleTimer = globalThis.setTimeout(() => {
                    idleFired = true;
                    currentController.abort(new DOMException(`No bytes received for ${idleTimeoutMs}ms`, 'TimeoutError'));
                }, idleTimeoutMs);
            };
            try {
                // a Request body can only be read once, so each attempt gets
                // its own clone of the input (the original is never consumed,
                // which previously made non-GET retries fail permanently with
                // "body used already"). Check the constructor exists first:
                // some fetch polyfills provide fetch without Request:
                const attemptInput = typeof Request !== 'undefined' && input instanceof Request
                    ? input.clone()
                    : input;
                // headers are normalized per attempt: given a function, its
                // values must be computed fresh for each (re)connection, and
                // the fresh copy carries the tracked last event id so
                // successive attempts stay spec-correct:
                const headers = normalizeHeaders(typeof inputHeaders === 'function'
                    ? await inputHeaders()
                    : inputHeaders);
                if (lastEventId !== undefined) {
                    if (lastEventId) {
                        // non-empty: the server-assigned id governs, it wins
                        // over whatever the caller supplied for the same field:
                        headers[LastEventId] = lastEventId;
                    }
                    else {
                        // an empty `id:` resets the buffer per the SSE spec: the
                        // header must go away, not fall back to the caller's
                        // stale value:
                        delete headers[LastEventId];
                    }
                }
                const response = await fetch(attemptInput, Object.assign(Object.assign({}, rest), { headers, signal: currentController.signal }));
                // per the spec, a 204 response tells the client to stop reconnecting:
                if (!inputOnOpen && response.status === 204) {
                    stopReconnecting = true;
                    throw new Error('Received a 204 response; per spec the client stops reconnecting');
                }
                // native EventSource reconnects to the final URL after
                // redirects; only string inputs are self-sufficient (a Request
                // input would lose its method/body this way):
                if (typeof input === 'string' && response.url && response.url !== input) {
                    input = response.url;
                }
                await onopen(response);
                // a successful reconnection resets the backoff schedule:
                backoffNext = Math.min(baseRetryInterval, retryCap);
                // every arriving block of bytes re-arms the idle timer, whether
                // or not it parses into a full message (comment heartbeats
                // count as connectivity):
                const linesChunk = getLines(getMessages(id => {
                    if (id) {
                        lastEventId = id;
                    }
                    else {
                        lastEventId = '';
                    }
                }, retry => {
                    serverRetryInterval = retry;
                }, onmessage));
                const onChunk = (arr) => {
                    resetIdle();
                    linesChunk(arr);
                };
                // arm the idle detector just ahead of the byte read, so the
                // opening-to-first-byte gap is covered too:
                resetIdle();
                await getBytes(response, onChunk);
                await (onclose === null || onclose === void 0 ? void 0 : onclose());
                dispose();
                resolve();
            }
            catch (err) {
                if (currentController.signal.aborted && !idleFired) {
                    // aborted from the outside: a caller abort (disposed and
                    // resolved elsewhere), a visibility switch (create() is
                    // coming), or a superseded attempt (the newer attempt
                    // aborted this one). None of these schedule anything:
                    return;
                }
                if (idleFired && curRequestController !== currentController) {
                    // an idle timer that outlived its attempt must not inject
                    // a retry into a newer attempt's schedule (the finally
                    // below clears the pending timer, but an already-firing
                    // callback can race an abort like any timeout callback):
                    return;
                }
                if (stopReconnecting) {
                    // the server told us to stop reconnecting (204):
                    dispose();
                    try {
                        // surface the stop to onerror-centric callers who do
                        // not await the returned promise; the interval it
                        // may return is meaningless (no retry follows):
                        onerror === null || onerror === void 0 ? void 0 : onerror(err);
                    }
                    catch (stopErr) {
                        // an onerror that throws overrides the outcome:
                        err = stopErr;
                    }
                    reject(err);
                    return;
                }
                scheduleRetry(err);
            }
            finally {
                globalThis.clearTimeout(idleTimer);
            }
        }
        create();
    });
}
function defaultOnOpen(response) {
    var _a, _b;
    // per the EventSource spec, a SSE connection is only established over a
    // 200 response with the text/event-stream MIME type; MIME types are
    // compared by their case-insensitive essence (ignoring parameters):
    const contentType = response.headers.get('content-type');
    const essence = (_b = (_a = contentType === null || contentType === void 0 ? void 0 : contentType.split(';')[0]) === null || _a === void 0 ? void 0 : _a.trim()) === null || _b === void 0 ? void 0 : _b.toLowerCase();
    if (response.status !== 200 || essence !== EventStreamContentType) {
        throw new Error(`Expected a 200 response with a ${EventStreamContentType} content-type, got status ${response.status} and content-type ${contentType !== null && contentType !== void 0 ? contentType : 'none'}`);
    }
}
//# sourceMappingURL=fetch.js.map