// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/* URL allowlists for values the app puts into an href, window.open or a
 * navigation. The values come from backend payloads and deploy configuration
 * (SSM parameters, env vars), so they are not attacker input today; these
 * checks make sure a tampered or mistyped value can never become a
 * javascript: or data: link, or send the browser to another site. */

/** Return `url` when it is an http(s) URL or a relative URL (which resolves
 * against this origin), else undefined. Use for every href or window.open
 * target built from server data. */
export function safeHref(url: unknown): string | undefined {
  if (typeof url !== 'string' || url === '') return undefined;
  try {
    const u = new URL(url, window.location.origin);
    if (u.protocol === 'http:' || u.protocol === 'https:') return url;
  } catch {
    /* unparseable: treat as unsafe */
  }
  return undefined;
}

/** Return `path` when it is a path on this origin ("/signout",
 * "/login.html?x=1"), else `fallback`. Rejects absolute URLs, any scheme,
 * protocol-relative "//host" and the "/\host" spelling browsers treat the
 * same way, and anything with leading whitespace or control characters. */
export function sameOriginPath(path: unknown, fallback: string): string {
  if (typeof path !== 'string') return fallback;
  if (!path.startsWith('/') || path.startsWith('//') || path.startsWith('/\\')) return fallback;
  // Browsers strip tab and newline characters inside URLs, so "/\t/host"
  // would become "//host". Refuse any control character outright.
  if (/[\u0000-\u001f\u007f]/.test(path)) return fallback;
  try {
    const origin = window.location.origin;
    if (new URL(path, origin).origin !== origin) return fallback;
  } catch {
    return fallback;
  }
  return path;
}
