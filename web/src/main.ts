import { initTheme } from './lib/theme.svelte';
import './app.css';
import { mount } from 'svelte';
import App from './App.svelte';

initTheme();

const target = document.getElementById('app');
if (!target) {
  throw new Error('Missing #app mount root');
}

mount(App, { target });
