(async () => {
  const status = document.querySelector('#state');
  try {
    await magpie.ready;
    const options = await magpie.options.get();
    const port = Number(options?.port) || 37987;
    if (!Number.isSafeInteger(port) || port < 1 || port > 65535) throw new Error('bad port');
    const base = magpie.service || ('http://127.0.0.1:' + port + '/');
    const target = new URL('ui', base);
    if (target.protocol !== 'http:' && target.protocol !== 'https:') throw new Error('bad service url');
    setTimeout(() => {
      const still = document.querySelector('#state');
      if (still) still.textContent = '本地服务尚未连接，请检查插件是否启用后重试。';
    }, 6000);
    location.replace(target.href);
  } catch {
    status.textContent = '无法连接本地服务。请确保插件已启用。';
  }
})();
