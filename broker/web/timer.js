// Browsers slow page timers in background tabs, which would delay approval notifications.
setInterval(() => postMessage(null), 1500);
