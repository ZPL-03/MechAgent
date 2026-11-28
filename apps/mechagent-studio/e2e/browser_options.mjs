import { existsSync } from "node:fs";

export function browserLaunchOptions() {
  const options = { headless: true };
  if (process.platform === "win32" && !process.env.CI) {
    const candidates = [
      process.env.MECHAGENT_BROWSER_PATH,
      "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
      "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
      "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
    ].filter(Boolean);
    const executablePath = candidates.find((candidate) => existsSync(candidate));
    if (executablePath) options.executablePath = executablePath;
  }
  return options;
}
