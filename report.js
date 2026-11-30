// Silent local diagnostics only. The visible "Report a problem" UI was removed
// by user request. This file remains for the existing asset/endpoint contract:
// it records uncaught page errors to the local log and shows nothing on screen.
(() => {
  'use strict';
  let logging = false;
  const logErr = (stage, error) => {
    if (logging) return;
    logging = true;
    try {
      fetch('/report/log', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          stage: String(stage).slice(0, 80),
          error: String(error).slice(0, 600)
        })
      }).catch(() => {}).finally(() => { logging = false; });
    } catch (e) { logging = false; }
  };
  addEventListener('unhandledrejection', e => logErr('page', (e.reason && e.reason.message) || e.reason));
  addEventListener('error', e => logErr('page', e.message));
})();
