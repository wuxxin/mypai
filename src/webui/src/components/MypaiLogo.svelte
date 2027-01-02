<script lang="ts">
  interface Props {
    size?: number;
    class?: string;
  }

  let { size = 16, class: className = '' }: Props = $props();
</script>

<svg
  xmlns="http://www.w3.org/2000/svg"
  viewBox="0 0 64 64"
  width={size}
  height={size}
  fill="none"
  aria-hidden="true"
  class="shrink-0 {className}"
>
  <rect x="2" y="2" width="60" height="60" rx="15" fill="oklch(0.2 0.025 250)" />
  <rect
    x="3"
    y="3"
    width="58"
    height="58"
    rx="14"
    stroke="oklch(0.74 0.12 230)"
    stroke-opacity="0.35"
    stroke-width="1.5"
  />
  <circle cx="32" cy="32" r="19" stroke="oklch(0.74 0.12 230)" stroke-width="4.5" />
  <circle cx="32" cy="32" r="6.5" fill="oklch(0.97 0.005 250)" />
  <circle
    cx="45.5"
    cy="18.5"
    r="5.2"
    fill="oklch(0.76 0.14 155)"
    stroke="oklch(0.2 0.025 250)"
    stroke-width="2.2"
  />
</svg>
