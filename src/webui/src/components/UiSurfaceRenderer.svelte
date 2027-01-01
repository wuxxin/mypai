<script lang="ts">
  import type { UiAction, UiComponent, UiSurface } from '../lib/types';
  import UiSurfaceNode from './UiSurfaceNode.svelte';

  interface Props {
    surface: UiSurface;
    readOnly?: boolean;
    onSubmit?: (actionId: string, values: Record<string, unknown>) => Promise<void> | void;
  }

  let { surface, readOnly = false, onSubmit }: Props = $props();

  function collectDefaults(components: UiComponent[], acc: Record<string, unknown>): void {
    for (const comp of components) {
      if (comp.type === 'choice_group') {
        if (comp.multiple) {
          acc[comp.id] = Array.isArray(comp.default)
            ? [...comp.default]
            : typeof comp.default === 'string'
              ? [comp.default]
              : [];
        } else {
          acc[comp.id] = typeof comp.default === 'string' ? comp.default : '';
        }
      } else if (comp.type === 'text_input') {
        acc[comp.id] = comp.default ?? '';
      } else if (comp.type === 'toggle') {
        acc[comp.id] = Boolean(comp.default);
      } else if (comp.type === 'card' || comp.type === 'section') {
        collectDefaults(comp.children ?? [], acc);
      }
    }
  }

  let values = $state<Record<string, unknown>>({});
  let submitting = $state<boolean>(false);

  $effect(() => {
    const initial: Record<string, unknown> = {};
    collectDefaults(surface.components ?? [], initial);
    values = initial;
  });

  function handleValueChange(id: string, val: unknown): void {
    values = { ...values, [id]: val };
  }

  async function handleAction(actionId: string): Promise<void> {
    if (!onSubmit || readOnly) return;
    submitting = true;
    try {
      await onSubmit(actionId, { ...values });
    } finally {
      submitting = false;
    }
  }

  function actionStyleClass(style?: UiAction['style']): string {
    if (style === 'primary') return 'bg-sky-600 text-white hover:bg-sky-500';
    if (style === 'ok') return 'bg-emerald-600 text-white hover:bg-emerald-500';
    if (style === 'warn') return 'bg-amber-600 text-white hover:bg-amber-500';
    if (style === 'danger') return 'bg-rose-600 text-white hover:bg-rose-500';
    return 'border border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700';
  }
</script>

<div class="mt-2.5 space-y-2.5 rounded-lg border border-slate-200 bg-slate-50 p-3 dark:border-slate-800 dark:bg-slate-900/70">
  {#if surface.title}
    <div class="text-xs font-semibold text-slate-800 dark:text-slate-200">{surface.title}</div>
  {/if}

  {#each surface.components ?? [] as comp, idx (idx)}
    <UiSurfaceNode
      component={comp}
      {values}
      {readOnly}
      {submitting}
      onValueChange={handleValueChange}
      onAction={handleAction}
    />
  {/each}

  {#if !readOnly && surface.actions && surface.actions.length > 0}
    <div class="flex flex-wrap gap-2 border-t border-slate-200 pt-2.5 dark:border-slate-800">
      {#each surface.actions as act (act.id)}
        <button
          type="button"
          disabled={submitting}
          onclick={() => void handleAction(act.id)}
          class="rounded-lg px-3 py-1.5 text-xs font-medium transition disabled:opacity-50 {actionStyleClass(
            act.style,
          )}"
        >
          {act.label}
        </button>
      {/each}
    </div>
  {/if}
</div>
