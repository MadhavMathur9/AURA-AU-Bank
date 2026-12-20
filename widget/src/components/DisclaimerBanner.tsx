import type { Strings } from '../i18n';

export function DisclaimerBanner({ text, aiEnabled, t }: { text?: string; aiEnabled: boolean; t: Strings }) {
  return (
    <div class="disclaimer">
      <p role="note">
        <strong>{t.aiTitle}</strong> {text || t.aiDefault}
      </p>
      {!aiEnabled && (
        <p class="notice" role="status">
          {t.keywordOnly}
        </p>
      )}
    </div>
  );
}
