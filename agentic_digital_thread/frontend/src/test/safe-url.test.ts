// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
// @vitest-environment jsdom
/* Security audit 1202 (05 hardening): the URL allowlists behind the admin
 * quick links, agent-card deep links and the logout redirect. */
import { describe, expect, it } from 'vitest';

import { safeHref, sameOriginPath } from '../lib/safe-url';

describe('safeHref', () => {
  it('keeps http(s) and relative URLs', () => {
    expect(safeHref('https://example.com/a?b=1')).toBe('https://example.com/a?b=1');
    expect(safeHref('http://example.com')).toBe('http://example.com');
    expect(safeHref('/admin.html')).toBe('/admin.html');
  });

  it('drops script, data and other schemes, and non-strings', () => {
    for (const bad of ['javascript:alert(1)', ' JaVaScRiPt:alert(1)', 'data:text/html,x', 'vbscript:x', 'file:///etc/passwd', '', null, undefined, 7]) {
      expect(safeHref(bad), String(bad)).toBeUndefined();
    }
  });
});

describe('sameOriginPath', () => {
  it('keeps paths on this origin', () => {
    expect(sameOriginPath('/signout', '/login.html')).toBe('/signout');
    expect(sameOriginPath('/login.html?next=1#x', '/x')).toBe('/login.html?next=1#x');
  });

  it('falls back for anything that could leave the origin', () => {
    for (const bad of [
      'https://attacker.example/',
      '//attacker.example/',
      '/\\attacker.example/',
      '/\t/attacker.example/',
      '/\n/attacker.example/',
      'javascript:alert(1)',
      'signout',
      ' /signout',
      '',
      null,
      undefined,
      {},
    ]) {
      expect(sameOriginPath(bad, '/login.html'), JSON.stringify(bad)).toBe('/login.html');
    }
  });
});
