// Online (GitHub Pages) version: there is no server, so the scan results come from
// jobs.json / status.json (rebuilt every 30 min by GitHub Actions) and everything you
// do (save, applied, hide, your profile) is kept in this browser on this device.
(function () {
  const get = (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch (e) { return d; } };
  const put = (k, v) => localStorage.setItem(k, JSON.stringify(v));
  const fresh = (u) => fetch(u + (u.includes('?') ? '&' : '?') + 't=' + Date.now()).then(r => r.json());

  window.CLOUD = async function (p, body) {
    const marks = get('jh_marks', {});        // id -> saved | applied | hidden | seen
    const appliedAt = get('jh_applied_at', {});
    const cutoff = localStorage.getItem('jh_seen_cutoff') || '';

    if (p === '/api/jobs') {
      const jobs = await fresh('jobs.json');
      for (const j of jobs) {
        j.status = marks[j.id] || ((j.first_seen || '') > cutoff ? 'new' : 'seen');
        j.applied_at = appliedAt[j.id] || null;
      }
      return jobs;
    }
    if (p === '/api/status') return fresh('status.json');
    if (p === '/api/job') {
      for (const id of (body.ids || [body.id])) {
        if (body.status) marks[id] = body.status;
        if (body.status === 'applied') appliedAt[id] = new Date().toISOString();
      }
      put('jh_marks', marks); put('jh_applied_at', appliedAt);
      return { ok: true };
    }
    if (p === '/api/mark_seen') {
      localStorage.setItem('jh_seen_cutoff', new Date().toISOString());
      for (const k in marks) if (marks[k] === 'new') delete marks[k];
      put('jh_marks', marks);
      return { ok: true };
    }
    if (p === '/api/profile') {
      if (body === undefined) return get('jh_profile', {});
      put('jh_profile', body);
      return { ok: true };
    }
    if (p === '/api/config') {
      if (body === undefined) return fresh('config.json');
      return { error: 'In the online version, settings live in config.json on GitHub (open your repository, click config.json, then the pencil icon). Your email login goes in the repository\'s Settings → Secrets.' };
    }
    if (p === '/api/refresh') { setTimeout(() => window.loadJobs && loadJobs(), 50); return { ok: true }; }
    if (p === '/api/test_email' || p === '/api/daily_now')
      return { ok: false, msg: 'Emails are sent by the GitHub scan. Add GMAIL_USER, GMAIL_APP_PASSWORD and ALERT_TO in your repository\'s Settings → Secrets and variables → Actions.' };
    return {};
  };

  document.addEventListener('DOMContentLoaded', () => {
    document.body.classList.add('cloud');
    const a = document.querySelector('a[href="/daily_preview"]');
    if (a) a.style.display = 'none';
  });
})();
