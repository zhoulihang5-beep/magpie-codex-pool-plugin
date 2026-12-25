// ChatGPT 订阅号池（magpie-codex-pool）：插件入口。
import { startGuiServer, GUI_PORT } from './lib/gui-service.mjs';

export const CodexPoolGuiPlugin = async (ctx, options) => {
  const raw = options?.port ?? GUI_PORT;
  const port = Number(raw);
  if (!Number.isSafeInteger(port) || port < 1 || port > 65535) throw new Error('ChatGPT 订阅号池 GUI: invalid service port');
  startGuiServer({ port }).catch(async (error) => {
    const message = 'ChatGPT 订阅号池 GUI service could not start (' + String(error?.message || error) + ')';
    try { await ctx?.client?.app?.log?.({ body: { service: 'codex-pool', level: 'warn', message } }); } catch {}
  });
  return {};
};
