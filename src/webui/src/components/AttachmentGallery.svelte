<script lang="ts">
  import { isInlineImage, safeAttachmentUrl, shortHandle } from '../lib/format';
  import type { AttachmentRecord } from '../lib/types';

  interface Props {
    attachments: Array<AttachmentRecord | string> | undefined;
    records?: AttachmentRecord[];
  }

  let { attachments, records }: Props = $props();

  const normalized = $derived.by(() => {
    const byId = new Map<string, AttachmentRecord>();
    for (const rec of records ?? []) {
      if (rec?.id) byId.set(rec.id, rec);
    }
    const raw = attachments ?? [];
    const seen = new Set<string>();
    const list: AttachmentRecord[] = [];
    if (raw.length === 0 && byId.size > 0) {
      list.push(...byId.values());
    } else {
      for (const item of raw) {
        if (typeof item === 'string') {
          const id = item.trim();
          if (!id || seen.has(id)) continue;
          seen.add(id);
          list.push(byId.get(id) ?? { id, filename: shortHandle(id) || id });
        } else if (item && typeof item === 'object' && item.id) {
          if (seen.has(item.id)) continue;
          seen.add(item.id);
          list.push({ ...(byId.get(item.id) ?? {}), ...item });
        }
      }
    }
    return list.map((att) => ({
      att,
      url: safeAttachmentUrl(att.id),
      label: att.filename || shortHandle(att.id) || att.id,
      mime: String(att.mime_type ?? '').split(';')[0].trim().toLowerCase(),
    }));
  });
</script>

{#if normalized.length > 0}
  <div class="mt-2.5 flex flex-wrap items-start gap-2">
    {#each normalized as { att, url, label, mime } (att.id)}
      {#if url}
        {#if isInlineImage(att)}
          <a
            href={url}
            target="_blank"
            rel="noopener noreferrer"
            class="group block overflow-hidden rounded-lg border border-slate-300 bg-slate-100 transition hover:border-sky-500/60 dark:border-slate-700/80 dark:bg-slate-950/70 dark:hover:border-sky-400/60"
            title={label}
          >
            <img
              src={url}
              alt={label}
              loading="lazy"
              class="max-h-44 max-w-[260px] object-contain transition group-hover:opacity-95"
            />
          </a>
        {:else if mime.startsWith('audio/')}
          <div class="flex flex-col gap-1 rounded-lg border border-slate-300 bg-slate-100 p-2 dark:border-slate-700/80 dark:bg-slate-950/80">
            <audio controls preload="none" src={url} class="h-8 max-w-[260px]"></audio>
            <a href={url} download={label} class="text-[11px] text-sky-700 hover:underline dark:text-sky-300">
              {label}
            </a>
          </div>
        {:else if mime.startsWith('video/')}
          <div class="flex flex-col gap-1 rounded-lg border border-slate-300 bg-slate-100 p-2 dark:border-slate-700/80 dark:bg-slate-950/80">
            <video controls preload="none" src={url} class="max-h-44 max-w-[280px] rounded">
              <track kind="captions" />
            </video>
            <a href={url} download={label} class="text-[11px] text-sky-700 hover:underline dark:text-sky-300">
              {label}
            </a>
          </div>
        {:else}
          <a
            href={url}
            download={label}
            class="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs text-slate-800 hover:border-sky-500/50 hover:text-slate-950 dark:border-slate-700/90 dark:bg-slate-900 dark:text-slate-200 dark:hover:text-white"
          >
            <span>📎</span>
            <span class="max-w-[200px] truncate">{label}</span>
          </a>
        {/if}
      {/if}
    {/each}
  </div>
{/if}
