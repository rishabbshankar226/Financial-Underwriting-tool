import { defineConfig } from "@playwright/test";
import { localSupabase } from "./tests/localSupabase";
import { TEST_API_ORIGIN } from "./tests/testCredentials";

// Sign-in runs against the local Supabase stack (`npx -y supabase@2.122.1 start` from the repository root).
const supabase = localSupabase();

export default defineConfig({
  testDir: "./tests",
  globalSetup: "./tests/globalSetup.ts",
  workers: 1,
  // New evaluations include a five-second presentation transition.
  timeout: 90_000,
  expect: { timeout: 10_000 },
  use: {
    baseURL: "http://127.0.0.1:5173",
    launchOptions: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH
      ? {
          executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
          args: ["--no-sandbox", "--disable-dev-shm-usage", "--no-zygote"],
        }
      : {},
  },
  webServer: [
    {
      command: "python3 tests/start_backend.py",
      url: "http://127.0.0.1:8000/health",
      reuseExistingServer: false,
      env: { SPREADLINE_E2E_SUPABASE: process.env.SPREADLINE_E2E_SUPABASE ?? "" },
    },
    {
      command: "npm run dev -- --host 127.0.0.1",
      url: "http://127.0.0.1:5173",
      reuseExistingServer: false,
      env: {
        VITE_API_URL: TEST_API_ORIGIN,
        VITE_SUPABASE_URL: supabase.apiUrl,
        VITE_SUPABASE_PUBLISHABLE_KEY: supabase.publishableKey,
      },
    },
  ],
});
