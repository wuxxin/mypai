import DOMPurify from 'dompurify';
import { marked } from 'marked';
import type { AttachmentRecord } from './types';

const INLINE_IMAGE_MIMES = new Set([
  'image/png',
  'image/jpeg',
  'image/gif',
  'image/webp',
  'image/avif',
  'image/bmp',
  'image/tiff',
]);

export function shortHandle(id: string | null | undefined): string {
  const raw = String(id ?? '').trim();
  if (!raw) return '';
  const dash = raw.indexOf('-');
  if (dash <= 0) return raw;
  const prefix = raw.slice(0, dash).toUpperCase();
  const body = raw.slice(dash + 1);
  if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(body)) {
    const hex = body.replace(/-/g, '').toLowerCase();
    return `${prefix}-${hex.slice(-4)}`;
  }
  return `${prefix}-${body.toLowerCase()}`;
}

export function safeAttachmentUrl(attId: string | null | undefined): string | null {
  const id = String(attId ?? '').trim();
  if (!id || !/^[A-Za-z0-9_-]+$/.test(id)) return null;
  return `/ui/attachments/${encodeURIComponent(id)}`;
}

export function isInlineImage(att: AttachmentRecord | null | undefined): boolean {
  if (!att) return false;
  if (att.is_image) return true;
  const mime = String(att.mime_type ?? '')
    .split(';')[0]
    .trim()
    .toLowerCase();
  return INLINE_IMAGE_MIMES.has(mime);
}

export function fmtCompactNumber(val: number | null | undefined): string {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '0';
  const n = Number(val);
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2).replace(/\.?0+$/, '')}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1).replace(/\.0$/, '')}k`;
  return n.toLocaleString();
}

export function fmtMiB(mib: number | null | undefined): string {
  if (mib === null || mib === undefined || Number.isNaN(Number(mib))) return '0 MiB';
  const n = Number(mib);
  if (n >= 1024) {
    return `${(n / 1024).toFixed(1).replace(/\.0$/, '')} GiB`;
  }
  return `${Math.round(n)} MiB`;
}

export function fmtTempC(val: number | null | undefined): string {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '—';
  return `${Math.round(Number(val) * 10) / 10}°C`;
}

export function fmtDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) return '—';
  const s = Math.max(0, Number(seconds));
  if (s < 1) return `${Math.round(s * 1000)}ms`;
  if (s < 60) return `${s.toFixed(1).replace(/\.0$/, '')}s`;
  const mins = Math.floor(s / 60);
  const remS = Math.round(s % 60);
  if (mins < 60) return remS > 0 ? `${mins}m ${remS}s` : `${mins}m`;
  const hrs = Math.floor(mins / 60);
  const remM = mins % 60;
  return remM > 0 ? `${hrs}h ${remM}m` : `${hrs}h`;
}

export function fmtRelativeTime(iso: string | null | undefined, nowMs: number = Date.now()): string {
  if (!iso) return '—';
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return iso;
  const diffSec = Math.round((nowMs - ts) / 1000);
  if (Math.abs(diffSec) < 5) return 'just now';
  if (diffSec > 0) {
    if (diffSec < 60) return `${diffSec}s ago`;
    if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
    if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
    return `${Math.floor(diffSec / 86400)}d ago`;
  }
  const ahead = -diffSec;
  if (ahead < 60) return `in ${ahead}s`;
  if (ahead < 3600) return `in ${Math.floor(ahead / 60)}m`;
  if (ahead < 86400) return `in ${Math.floor(ahead / 3600)}h`;
  return `in ${Math.floor(ahead / 86400)}d`;
}

export function fmtClockTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

export function fmtShortDateTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString([], {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function renderSafeMarkdown(markdown: string): string {
  const raw = String(markdown ?? '');
  if (!raw.trim()) return '';
  const html = marked.parse(raw, { async: false, gfm: true, breaks: true }) as string;
  if (typeof DOMPurify?.sanitize === 'function') {
    return DOMPurify.sanitize(html, {
      USE_PROFILES: { html: true },
      FORBID_TAGS: ['script', 'style', 'iframe', 'object', 'embed', 'form'],
      FORBID_ATTR: ['onerror', 'onload', 'onclick', 'onmouseover', 'style'],
    });
  }
  // Fallback defense if invoked in a DOM-less test environment without jsdom
  return html
    .replace(/<script[\s\S]*?<\/script>/gi, '')
    .replace(/\son\w+="[^"]*"/gi, '')
    .replace(/javascript:/gi, '');
}
