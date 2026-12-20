export function Notice({ error, info }: { error?: string | null; info?: string | null }) {
  const hasError = Boolean(error && error.trim());
  const hasInfo = Boolean(info && info.trim());
  return (
    <>
      {hasError && (
        <p className="notice error" role="alert">
          {error}
        </p>
      )}
      {hasInfo && (
        <p className="notice info" role="status">
          {info}
        </p>
      )}
    </>
  );
}
