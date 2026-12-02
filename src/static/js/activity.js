(function () {
  'use strict';

  let active = document.visibilityState === 'visible' && document.hasFocus();
  const subscribers = new Set();

  function syncActivity() {
    const nextActive = document.visibilityState === 'visible' && document.hasFocus();
    document.documentElement.classList.toggle('page-inactive', !nextActive);
    if (nextActive === active) return;
    active = nextActive;
    subscribers.forEach((fn) => {
      try {
        fn(active);
      } catch (err) {
        console.error('Page activity subscriber failed:', err);
      }
    });
  }

  ['visibilitychange'].forEach((eventName) => {
    document.addEventListener(eventName, () => {
      try { syncActivity(); } catch (err) { console.error('Page activity update failed:', err); }
    });
  });
  ['focus', 'blur', 'pageshow', 'pagehide'].forEach((eventName) => {
    window.addEventListener(eventName, () => {
      try { syncActivity(); } catch (err) { console.error('Page activity update failed:', err); }
    });
  });

  document.documentElement.classList.toggle('page-inactive', !active);
  window.PageActivity = {
    isActive() {
      return document.visibilityState === 'visible' && document.hasFocus();
    },
    onChange(fn) {
      subscribers.add(fn);
      return () => subscribers.delete(fn);
    },
  };
})();
