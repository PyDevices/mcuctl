const emuPrefix = "emu://";

/** Resolve a device as the CLI's instance_for_device does. */
export function instanceForDevice<T extends { name: string; uartPort?: number }>(
  device: string | undefined,
  running: readonly T[]
): T | undefined {
  const dev = (device ?? "").trim();
  if (dev.toLowerCase().startsWith(emuPrefix)) {
    const name = dev.slice(emuPrefix.length).trim().replace(/^\/+|\/+$/g, "");
    if (name) {
      const sanitized = name
        .trim()
        .replace(/[^a-zA-Z0-9._-]+/g, "-")
        .replace(/^[-.]+|[-.]+$/g, "");
      const wanted = sanitized || "default";
      return running.find((instance) => instance.name === wanted);
    }
    return running.find((instance) => instance.name === "default") ??
      (running.length === 1 ? running[0] : undefined);
  }

  const socket = /^socket:\/\/(?:127\.0\.0\.1|localhost):(\d+)$/i.exec(dev);
  if (!socket) {
    return undefined;
  }
  const port = Number(socket[1]);
  return running.find((instance) => (instance.uartPort ?? 0) === port);
}
