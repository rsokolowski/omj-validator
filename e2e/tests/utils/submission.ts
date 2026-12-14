/**
 * Submission utility functions for E2E tests.
 */

import { Page, expect } from '@playwright/test';
import * as fs from 'fs';
import * as path from 'path';
import * as crypto from 'crypto';

/**
 * A fixture photo with random bytes after the JPEG end marker: the same picture,
 * but a new file to the server. The API refuses to grade the same photos twice
 * for a task and asks before taking a photo sent for another task
 * (app/resubmission.py), so every submission in a test sends a fresh copy.
 */
export function uniquePhoto(filePath: string) {
  return {
    name: path.basename(filePath),
    mimeType: 'image/jpeg',
    buffer: Buffer.concat([fs.readFileSync(filePath), crypto.randomBytes(16)]),
  };
}

/**
 * Helper to upload files and submit.
 * Handles the React state update race condition by waiting for proper element states.
 *
 * @param page - Playwright page object
 * @param files - Single file path or array of file paths to upload
 * @param options - Optional configuration
 * @param options.skipSubmit - If true, only upload files without clicking submit
 */
export async function uploadAndSubmit(
  page: Page,
  files: string | string[],
  options?: { skipSubmit?: boolean }
) {
  await page.waitForLoadState('networkidle');

  const fileInput = page.locator('input[type="file"][accept="image/*"]');
  await expect(fileInput).toBeAttached({ timeout: 10000 });
  await fileInput.setInputFiles((Array.isArray(files) ? files : [files]).map(uniquePhoto));

  if (!options?.skipSubmit) {
    const submitButton = page.getByRole('button', { name: /prześlij/i });
    await expect(submitButton).toBeEnabled({ timeout: 5000 });
    await submitButton.click();
  }
}
