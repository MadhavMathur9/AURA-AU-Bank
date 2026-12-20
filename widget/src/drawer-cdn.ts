import * as drawer from './drawer';

(globalThis as unknown as Record<symbol, unknown>)[Symbol.for('au-ai-assistant.drawer')] = drawer;
