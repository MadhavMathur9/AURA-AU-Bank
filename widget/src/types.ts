export type Lang = 'auto' | 'en' | 'hi-Deva' | 'hi-Latn';

export interface DrawerProps {
  host: HTMLElement;
  apiBase: string;
  lang: Lang;
  sessionId: string;
  open: boolean;
  /** Query typed into the search bar before the drawer opened. */
  initialQuery?: string;
  /** Incremented on every open request so the drawer can react to new initial queries. */
  requestId: number;
  onClose(): void;
}

export interface DrawerModule {
  render(container: Element, props: DrawerProps): void;
  unmount(container: Element): void;
}

export interface Citation {
  index: number;
  chunk_id: string;
  url: string;
  title: string;
  heading_path?: string | string[];
  effective_date?: string | null;
}

export interface Chip {
  id: string;
  label: string;
  query?: string;
  url?: string;
}

export interface ChipGroup {
  kind: 'suitability' | 'support';
  chips: Chip[];
}

export interface Meta {
  turn_id: string;
  route: string;
  detected_language: string;
  cache_hit: boolean;
  pii_warning: string | null;
  ai_generation_enabled: boolean;
}

export interface Done {
  turn_id: string;
  latency_ms: number;
  refusal: boolean;
  grounded: boolean;
}

export interface WidgetConfig {
  config_version: number;
  branding?: { primary?: string; accent?: string; title?: string; logo_text?: string };
  starter_chips: { label: string; query: string }[];
  ai_generation_enabled: boolean;
  support_links: { label: string; url: string }[];
  disclaimer?: string;
}
