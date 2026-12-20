import { render as prender } from 'preact';
import { App } from './App';
import type { DrawerProps } from './types';

export function render(container: Element, props: DrawerProps) {
  prender(<App {...props} />, container);
}

export function unmount(container: Element) {
  prender(null, container);
}
