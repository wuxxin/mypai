<script lang="ts">
  import type { ChoiceOption, KvRow, UiAction, UiComponent } from '../lib/types';
  import UiSurfaceNode from './UiSurfaceNode.svelte';

  interface Props {
    component: UiComponent;
    values: Record<string, unknown>;
    readOnly?: boolean;
    submitting?: boolean;
    onValueChange: (id: string, value: unknown) => void;
    onAction: (actionId: string) => void;
  }

  let {
    component,
    values,
    readOnly = false,
    submitting = false,
    onValueChange,
    onAction,
  }: Props = $props();

  function textToneClass(tone?: string): string {
    if (tone === 'muted') return 'text-slate-600 dark:text-slate-400';
    if (tone === 'accent') return 'text-sky-700 dark:text-sky-300';
    if (tone === 'ok') return 'text-emerald-700 dark:text-emerald-300';
    if (tone === 'warn') return 'text-amber-700 dark:text-amber-300';
    if (tone === 'bad') return 'text-rose-700 dark:text-rose-300';
    return 'text-slate-800 dark:text-slate-200';
  }

  function badgeToneClass(tone?: string): string {
    if (tone === 'accent') {
      return 'border-sky-500/40 bg-sky-500/10 text-sky-700 dark:bg-sky-500/15 dark:text-sky-200';
    }
    if (tone === 'ok') {
      return 'border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-200';
    }
    if (tone === 'warn') {
      return 'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-200';
    }
    if (tone === 'bad') {
      return 'border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200';
    }
    return 'border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800/80 dark:text-slate-300';
  }

  function actionStyleClass(style?: UiAction['style']): string {
    if (style === 'primary') return 'bg-sky-600 text-white hover:bg-sky-500';
    if (style === 'ok') return 'bg-emerald-600 text-white hover:bg-emerald-500';
    if (style === 'warn') return 'bg-amber-600 text-white hover:bg-amber-500';
    if (style === 'danger') return 'bg-rose-600 text-white hover:bg-rose-500';
    return 'border border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700';
  }

  function normalizeOption(opt: ChoiceOption | string): ChoiceOption {
    if (typeof opt === 'string') return { value: opt, label: opt };
    return { value: opt.value, label: opt.label || opt.value };
  }

  function normalizeKvRow(row: KvRow | [string, string]): KvRow {
    if (Array.isArray(row)) return { key: String(row[0] ?? ''), value: String(row[1] ?? '') };
    return { key: row.key, value: row.value };
  }

  function toggleMultiChoice(id: string, optionValue: string): void {
    const cur = Array.isArray(values[id]) ? ([...values[id]] as string[]) : [];
    const idx = cur.indexOf(optionValue);
    if (idx >= 0) {
      cur.splice(idx, 1);
    } else {
      cur.push(optionValue);
    }
    onValueChange(id, cur);
  }
</script>

{#if component.type === 'card'}
  <div class="rounded-lg border border-slate-200 bg-white p-3 dark:border-slate-700/80 dark:bg-slate-950/60">
    {#if component.title}
      <div class="text-xs font-semibold text-slate-900 dark:text-slate-100">{component.title}</div>
    {/if}
    {#if component.subtitle}
      <div class="text-[11px] text-slate-600 dark:text-slate-400">{component.subtitle}</div>
    {/if}
    <div class="mt-2 space-y-2">
      {#each component.children as child, idx (idx)}
        <UiSurfaceNode
          component={child}
          {values}
          {readOnly}
          {submitting}
          {onValueChange}
          {onAction}
        />
      {/each}
    </div>
  </div>
{:else if component.type === 'section'}
  <div class="space-y-1.5 border-l-2 border-slate-300 pl-3 dark:border-slate-700/70">
    {#if component.title}
      <div class="text-[11px] font-semibold tracking-wide text-slate-600 uppercase dark:text-slate-400">
        {component.title}
      </div>
    {/if}
    {#each component.children as child, idx (idx)}
      <UiSurfaceNode
        component={child}
        {values}
        {readOnly}
        {submitting}
        {onValueChange}
        {onAction}
      />
    {/each}
  </div>
{:else if component.type === 'text'}
  <p
    class="text-xs leading-relaxed {textToneClass(component.tone)} {component.monospace
      ? 'font-mono text-[11px]'
      : ''}"
  >
    {component.text}
  </p>
{:else if component.type === 'badge'}
  <span
    class="mr-1.5 inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] font-semibold {badgeToneClass(
      component.tone,
    )}"
  >
    {component.label}
  </span>
{:else if component.type === 'kv_table'}
  <div class="overflow-hidden rounded-lg border border-slate-200 dark:border-slate-800">
    <table class="w-full text-left text-xs">
      <tbody>
        {#each component.rows.map(normalizeKvRow) as row, idx (idx)}
          <tr class="border-b border-slate-200 last:border-b-0 dark:border-slate-800/80">
            <th class="w-1/3 bg-slate-100 px-2.5 py-1.5 font-medium text-slate-600 dark:bg-slate-900/80 dark:text-slate-400">
              {row.key}
            </th>
            <td class="bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-800 dark:bg-transparent dark:text-slate-200">
              {row.value}
            </td>
          </tr>
        {/each}
      </tbody>
    </table>
  </div>
{:else if component.type === 'list'}
  {#if component.ordered}
    <ol class="list-decimal space-y-1 pl-5 text-xs text-slate-700 dark:text-slate-300">
      {#each component.items as item, idx (idx)}
        <li>{item}</li>
      {/each}
    </ol>
  {:else}
    <ul class="list-disc space-y-1 pl-5 text-xs text-slate-700 dark:text-slate-300">
      {#each component.items as item, idx (idx)}
        <li>{item}</li>
      {/each}
    </ul>
  {/if}
{:else if component.type === 'divider'}
  <hr class="border-slate-200 dark:border-slate-800" />
{:else if component.type === 'choice_group' && !readOnly}
  <fieldset class="space-y-1.5">
    <legend class="text-xs font-medium text-slate-800 dark:text-slate-200">
      {component.label}
      {#if component.required}
        <span class="text-rose-500 dark:text-rose-400">*</span>
      {/if}
    </legend>
    <div class="flex flex-wrap gap-1.5">
      {#each component.options.map(normalizeOption) as opt (opt.value)}
        <button
          type="button"
          onclick={() =>
            component.multiple
              ? toggleMultiChoice(component.id, opt.value)
              : onValueChange(component.id, opt.value)}
          aria-pressed={component.multiple
            ? Array.isArray(values[component.id]) &&
              (values[component.id] as string[]).includes(opt.value)
            : values[component.id] === opt.value}
          class="rounded-lg border px-2.5 py-1 text-xs font-medium transition {(component.multiple
            ? Array.isArray(values[component.id]) &&
              (values[component.id] as string[]).includes(opt.value)
            : values[component.id] === opt.value)
            ? 'border-sky-500 bg-sky-500/15 text-sky-800 dark:border-sky-400 dark:bg-sky-500/20 dark:text-sky-100'
            : 'border-slate-300 bg-white text-slate-700 hover:border-slate-400 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-300 dark:hover:border-slate-500'}"
        >
          {opt.label}
        </button>
      {/each}
    </div>
  </fieldset>
{:else if component.type === 'text_input' && !readOnly}
  <label class="block space-y-1">
    <span class="text-xs font-medium text-slate-800 dark:text-slate-200">
      {component.label}
      {#if component.required}
        <span class="text-rose-500 dark:text-rose-400">*</span>
      {/if}
    </span>
    {#if component.multiline}
      <textarea
        rows="3"
        placeholder={component.placeholder ?? ''}
        value={String(values[component.id] ?? '')}
        oninput={(e) => onValueChange(component.id, (e.currentTarget as HTMLTextAreaElement).value)}
        class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder-slate-500"
      ></textarea>
    {:else}
      <input
        type="text"
        placeholder={component.placeholder ?? ''}
        value={String(values[component.id] ?? '')}
        oninput={(e) => onValueChange(component.id, (e.currentTarget as HTMLInputElement).value)}
        class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 placeholder-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100 dark:placeholder-slate-500"
      />
    {/if}
  </label>
{:else if component.type === 'toggle' && !readOnly}
  <label class="flex items-start gap-2.5 text-xs">
    <input
      type="checkbox"
      checked={Boolean(values[component.id])}
      onchange={(e) => onValueChange(component.id, (e.currentTarget as HTMLInputElement).checked)}
      class="mt-0.5 h-3.5 w-3.5 rounded border-slate-400 bg-white accent-sky-500 dark:border-slate-600 dark:bg-slate-950"
    />
    <span>
      <span class="font-medium text-slate-800 dark:text-slate-200">{component.label}</span>
      {#if component.description}
        <span class="block text-[11px] text-slate-600 dark:text-slate-400">{component.description}</span>
      {/if}
    </span>
  </label>
{:else if component.type === 'action_bar' && !readOnly}
  <div class="flex flex-wrap gap-2 pt-1">
    {#each component.actions as act (act.id)}
      <button
        type="button"
        disabled={submitting}
        onclick={() => onAction(act.id)}
        class="rounded-lg px-3 py-1.5 text-xs font-medium transition disabled:opacity-50 {actionStyleClass(
          act.style,
        )}"
      >
        {act.label}
      </button>
    {/each}
  </div>
{/if}
