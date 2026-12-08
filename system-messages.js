// The native host supplies the packaged catalog at document start. Only call this
// on application status/error fields. Chat content, file paths and logs are data.
(() => {
  const entries = Object.entries(window.vpsDeskMessages || {});
  const exact = new Map(entries.filter(([key]) => !key.includes("{value}")));
  const templates = entries.filter(([key]) => key.includes("{value}")).map(([key, labels]) => {
    const [prefix, suffix] = key.split("{value}");
    return {prefix, suffix, labels};
  });
  const wrappers = new Set(["SSH недоступен. ", "Снимок сохранён на Mac. Повтори отправку. "]);
  function translate(text, language, depth) {
    if (typeof text !== "string") return text;
    if (language === "ru") return exact.get(text)?.[2] || text;
    const column = language === "zh-Hans" ? 1 : 0;
    if (exact.has(text)) return exact.get(text)[column];
    for (const {prefix, suffix, labels} of templates) {
      if (!text.startsWith(prefix) || !text.endsWith(suffix) || text.length < prefix.length + suffix.length) continue;
      const value = text.slice(prefix.length, text.length - suffix.length);
      const argument = depth < 2 && wrappers.has(prefix) ? translate(value, language, depth + 1) : value;
      return labels[column].replace("{value}", () => argument);
    }
    return text;
  }
  window.systemMessage = (text, language = window.vpsDeskLanguage) => translate(text, language, 0);
})();
