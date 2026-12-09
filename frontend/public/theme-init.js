(() => {
  try {
    const mode = localStorage.getItem('fkjob-theme');
    const dark =
      mode === 'dark' ||
      (mode !== 'light' && matchMedia('(prefers-color-scheme: dark)').matches);
    document.documentElement.classList.toggle('dark', dark);
    document.documentElement.style.colorScheme = dark ? 'dark' : 'light';
  } catch {
    // Storage may be unavailable in restricted browser sessions.
  }
})();
