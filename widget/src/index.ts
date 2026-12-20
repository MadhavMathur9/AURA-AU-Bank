import { defineAssistant } from './element';

export { defineAssistant } from './element';
export type { DrawerProps, Lang } from './types';

// npm / dev entry: the drawer is code-split and lazy-loaded by the host bundler.
export const AuAiAssistant = defineAssistant(() => import('./drawer'));
