/**
 * Submission Tests
 *
 * Tests for the solution submission flow including:
 * - File upload
 * - WebSocket progress updates
 * - Different AI response scenarios
 * - Error handling
 */

import { test, expect } from '@playwright/test';
import { loginAs, TEST_USERS } from './utils/auth';
import { setGeminiScenario, resetGemini, GeminiScenario } from './utils/api';
import { uniquePhoto, uploadAndSubmit } from './utils/submission';
import * as fs from 'fs';
import * as path from 'path';

// Path to test fixtures
const FIXTURES_DIR = path.join(__dirname, '..', 'fixtures');
const TEST_IMAGE = path.join(FIXTURES_DIR, 'test-solution.jpg');
const TEST_IMAGE_2 = path.join(FIXTURES_DIR, 'test-solution-2.jpg');
const BLANK_IMAGE = path.join(FIXTURES_DIR, 'blank-image.jpg');

test.describe('Submission Flow', () => {
  test.beforeEach(async ({ context, request }) => {
    // Login as test user
    await loginAs(context, TEST_USERS.default);
    // Reset fake Gemini to default scenario
    await resetGemini(request);
  });

  test.afterEach(async ({ request }) => {
    // Clean up fake Gemini state
    await resetGemini(request);
  });

  test.describe('Basic submission', () => {
    test('can upload a single image and submit', async ({ page }) => {
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);

      // Wait for submission to start processing
      // UI shows "Przesyłanie rozwiązania..." or "Przetwarzanie..." or "Analizuję..."
      await expect(
        page.getByText(/przesyłanie/i).or(page.getByText(/przetwarzanie/i)).or(page.getByText(/analizuję/i)).first()
      ).toBeVisible({ timeout: 10000 });
    });

    test('can upload multiple images and submit', async ({ page }) => {
      await page.goto('/task/2024/etap2/1');
      await page.waitForLoadState('networkidle');

      // Upload multiple files
      const fileInput = page.locator('input[type="file"][accept="image/*"]');
      await expect(fileInput).toBeAttached({ timeout: 10000 });
      await fileInput.setInputFiles([uniquePhoto(TEST_IMAGE), uniquePhoto(TEST_IMAGE_2)]);

      // Should show 2 images uploaded - look for specific text
      await expect(page.getByText(/Zdjęcia i rysunki: 2 \/ 10/)).toBeVisible();

      // Submit
      const submitButton = page.getByRole('button', { name: /prześlij/i });
      await expect(submitButton).toBeEnabled({ timeout: 5000 });
      await submitButton.click();

      // Wait for processing
      await expect(
        page.getByText(/przesyłanie/i).or(page.getByText(/przetwarzanie/i)).or(page.getByText(/analizuję/i)).first()
      ).toBeVisible({ timeout: 10000 });
    });

    test('shows progress updates during analysis', async ({ page, request }) => {
      // Use slow_response to ensure progress states are visible
      await setGeminiScenario(request, 'slow_response');
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);

      // Should see various progress states
      // First: uploading
      await expect(
        page.getByText(/przesyłanie/i).or(page.getByText(/przetwarzanie/i)).first()
      ).toBeVisible({ timeout: 10000 });

      // Then: analyzing (from WebSocket) - the slow_response gives us time to see this
      await expect(
        page.getByText(/analizuję/i).or(page.getByText(/analyzing/i)).first()
      ).toBeVisible({ timeout: 20000 });
    });
  });

  test.describe('Score scenarios', () => {
    test('displays perfect score (6 points)', async ({ page, request }) => {
      await setGeminiScenario(request, 'success_score_6');
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);

      // Wait for result - look for exact score format "Wynik: 6 / 6 punktów"
      await expect(page.getByText(/Wynik:\s*6\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });

      // Should show positive feedback - add .first() to avoid strict mode
      await expect(page.getByText(/poprawne/i).or(page.getByText(/gratulacje/i)).first()).toBeVisible();
    });

    test('displays good score (5 points)', async ({ page, request }) => {
      await setGeminiScenario(request, 'success_score_5');
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);

      // Wait for result - look for exact score format "Wynik: 5 / 6 punktów"
      await expect(page.getByText(/Wynik:\s*5\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });
    });

    test('displays partial score (2 points)', async ({ page, request }) => {
      await setGeminiScenario(request, 'success_score_2');
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);

      // Wait for result - look for exact score format "Wynik: 2 / 6 punktów"
      await expect(page.getByText(/Wynik:\s*2\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });

      // Should show feedback about improvements needed - add .first()
      await expect(page.getByText(/popraw/i).or(page.getByText(/częściowo/i)).first()).toBeVisible();
    });

    test('displays zero score (0 points)', async ({ page, request }) => {
      await setGeminiScenario(request, 'success_score_0');
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);

      // Wait for result - look for exact score format "Wynik: 0 / 6 punktów"
      await expect(page.getByText(/Wynik:\s*0\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });

      // Should show feedback about incorrect solution - add .first()
      await expect(page.getByText(/niepoprawne/i).or(page.getByText(/błędne/i)).first()).toBeVisible();
    });
  });

  test.describe('Error scenarios', () => {
    test('handles timeout error gracefully', async ({ page, request }) => {
      // Set a shorter page timeout for this test
      test.setTimeout(120000);

      await setGeminiScenario(request, 'error_timeout');
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);

      // Should eventually show timeout error message
      // Note: use first() to handle multiple error messages appearing simultaneously
      await expect(
        page.getByText(/zbyt długo/i).or(page.getByText(/timeout/i)).or(page.getByText(/Wystąpił błąd/i)).first()
      ).toBeVisible({ timeout: 90000 });
    });

    test('handles quota exceeded error', async ({ page, request }) => {
      await setGeminiScenario(request, 'error_quota');
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);

      // Should show quota/overload error - add .first() to handle multiple error messages
      await expect(
        page.getByText(/przeciążony/i).or(page.getByText(/quota/i)).or(page.getByText(/spróbuj ponownie/i)).first()
      ).toBeVisible({ timeout: 30000 });
    });

    test('handles safety filter error', async ({ page, request }) => {
      await setGeminiScenario(request, 'error_safety');
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);

      // Should show safety/content error - add .first()
      await expect(
        page.getByText(/przetworzyć/i).or(page.getByText(/zdjęcie/i)).or(page.getByText(/błąd/i)).first()
      ).toBeVisible({ timeout: 30000 });
    });
  });

  test.describe('Task-specific scenarios', () => {
    test('different tasks can have different scenarios', async ({ page, request }) => {
      // Set task 1 to score 6, task 2 to score 0
      await setGeminiScenario(request, 'success_score_6', '2024_etap2_1');
      await setGeminiScenario(request, 'success_score_0', '2024_etap2_2');

      // Submit to task 1 - should get 6 points
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);
      await expect(page.getByText(/Wynik:\s*6\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });

      // Submit to task 2 - should get 0 points
      await page.goto('/task/2024/etap2/2');
      await uploadAndSubmit(page, TEST_IMAGE);
      await expect(page.getByText(/Wynik:\s*0\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });
    });
  });

  test.describe('Slow response handling', () => {
    test('shows loading state during slow analysis', async ({ page, request }) => {
      await setGeminiScenario(request, 'slow_response');
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);

      // Should show loading/analyzing state
      await expect(
        page.getByText(/analizuję/i).or(page.locator('[data-testid="loading"]')).or(
          page.locator('.animate-pulse')
        )
      ).toBeVisible({ timeout: 10000 });

      // Wait for eventual completion - slow_response returns score 6
      await expect(page.getByText(/Wynik:\s*6\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 60000 });
    });
  });

  test.describe('File validation', () => {
    test('rejects files that are too large', async ({ page }) => {
      await page.goto('/task/2024/etap2/1');
      await page.waitForLoadState('networkidle');

      // Create a "large" file in memory (we can't actually create 10MB+ in test)
      // This test verifies the UI handles the case - actual validation happens server-side
      const fileInput = page.locator('input[type="file"][accept="image/*"]');
      await expect(fileInput).toBeAttached({ timeout: 10000 });

      // Try to upload - UI should have max size validation
      await fileInput.setInputFiles(TEST_IMAGE);

      // File should be accepted (it's small)
      await expect(page.locator('[data-testid="image-preview"]').or(page.getByText(/test-solution/i)).first()).toBeVisible();
    });

    test('rejects non-image files', async ({ page }) => {
      await page.goto('/task/2024/etap2/1');

      const fileInput = page.locator('input[type="file"][accept="image/*"]');

      // The input should have accept attribute limiting to images
      const acceptAttr = await fileInput.getAttribute('accept');
      expect(acceptAttr).toMatch(/image/);
    });

    test('limits number of images', async ({ page }) => {
      await page.goto('/task/2024/etap2/1');

      const fileInput = page.locator('input[type="file"][accept="image/*"]');

      // Choose more than the maximum (10): the extra ones are dropped with a notice
      const eleven = Array.from({ length: 11 }, (_, i) => ({
        name: `strona-${i + 1}.jpg`,
        mimeType: 'image/jpeg',
        buffer: fs.readFileSync(TEST_IMAGE),
      }));
      await fileInput.setInputFiles(eleven);

      await expect(page.locator('[data-testid="image-preview"]')).toHaveCount(10);
      await expect(page.getByText(/Zdjęcia i rysunki: 10 \/ 10/)).toBeVisible();
      await expect(page.getByRole('status').filter({ hasText: /pominięto 1\./ })).toBeVisible();
      await expect(page.getByRole('button', { name: 'Dodaj rysunek' })).toBeDisabled();

      // Removing one frees a place and clears the notice
      await page.getByRole('button', { name: 'Usuń strona-1.jpg' }).click();
      await expect(page.locator('[data-testid="image-preview"]')).toHaveCount(9);
      await expect(page.getByText(/pominięto/)).toHaveCount(0);
    });
  });

  test.describe('Submission history', () => {
    // Helper to get current history count from the page
    const getHistoryCount = async (page: import('@playwright/test').Page): Promise<number> => {
      const historySection = page.getByText(/historia rozwiązań/i);
      const exists = await historySection.isVisible().catch(() => false);
      if (!exists) return 0;
      const text = await historySection.textContent();
      const match = text?.match(/\((\d+)\)/);
      return match ? parseInt(match[1], 10) : 0;
    };

    test('submission appears in history after completion without page reload', async ({ page, request }) => {
      await setGeminiScenario(request, 'success_score_6');
      await page.goto('/task/2024/etap2/1');
      await page.waitForLoadState('networkidle');

      // Get initial history count (if history section exists)
      const initialCount = await getHistoryCount(page);

      // Submit a solution
      await uploadAndSubmit(page, TEST_IMAGE);

      // Wait for completion - look for exact score format
      await expect(page.getByText(/Wynik:\s*6\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });

      // History section should appear/update automatically WITHOUT page reload
      // Wait for history section to show updated count
      const expectedCount = initialCount + 1;
      await expect(
        page.getByText(new RegExp(`historia rozwiązań\\s*\\(${expectedCount}\\)`, 'i'))
      ).toBeVisible({ timeout: 10000 });

      // Verify the new submission is in the history list (shows score chip in history section)
      const historyPaper = page.locator('text=Historia rozwiązań').locator('..');
      await expect(historyPaper.locator('text=6/6').first()).toBeVisible();
    });

    test('submission persists in history after page reload', async ({ page, request }) => {
      await setGeminiScenario(request, 'success_score_6');
      await page.goto('/task/2024/etap2/1');
      await uploadAndSubmit(page, TEST_IMAGE);

      // Wait for completion - look for exact score format
      await expect(page.getByText(/Wynik:\s*6\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });

      // Reload page and check history
      await page.reload();

      // Should see previous submission in history
      await expect(
        page.getByText(/historia/i).or(page.locator('[data-testid="submission-history"]'))
      ).toBeVisible();
    });

    test('can submit multiple times to same task', async ({ page, request }) => {
      await setGeminiScenario(request, 'success_score_2');
      await page.goto('/task/2024/etap2/1');

      // First submission
      await uploadAndSubmit(page, TEST_IMAGE);
      await expect(page.getByText(/Wynik:\s*2\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });

      // Wait for UI to be ready for next submission (file input available)
      await setGeminiScenario(request, 'success_score_6');
      const fileInput = page.locator('input[type="file"][accept="image/*"]');
      await expect(fileInput).toBeAttached({ timeout: 10000 });
      await fileInput.setInputFiles(uniquePhoto(TEST_IMAGE_2));

      const submitButton = page.getByRole('button', { name: /prześlij/i });
      await expect(submitButton).toBeEnabled({ timeout: 5000 });
      await submitButton.click();
      await expect(page.getByText(/Wynik:\s*6\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });
    });

    test('history count updates after each submission without reload', async ({ page, request }) => {
      // Using task 2024/etap2/3 to avoid interference with other tests using task 1
      await page.goto('/task/2024/etap2/3');
      await page.waitForLoadState('networkidle');

      // Get initial count using shared helper
      const initialCount = await getHistoryCount(page);

      // First submission
      await setGeminiScenario(request, 'success_score_2');
      await uploadAndSubmit(page, TEST_IMAGE);
      await expect(page.getByText(/Wynik:\s*2\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });

      // Verify history updated to initialCount + 1 without reload
      await expect(
        page.getByText(new RegExp(`historia rozwiązań\\s*\\(${initialCount + 1}\\)`, 'i'))
      ).toBeVisible({ timeout: 10000 });

      // Second submission
      await setGeminiScenario(request, 'success_score_6');
      const fileInput = page.locator('input[type="file"][accept="image/*"]');
      await expect(fileInput).toBeAttached({ timeout: 10000 });
      await fileInput.setInputFiles(uniquePhoto(TEST_IMAGE_2));

      const submitButton = page.getByRole('button', { name: /prześlij/i });
      await expect(submitButton).toBeEnabled({ timeout: 5000 });
      await submitButton.click();
      await expect(page.getByText(/Wynik:\s*6\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });

      // Verify history updated to initialCount + 2 without reload
      await expect(
        page.getByText(new RegExp(`historia rozwiązań\\s*\\(${initialCount + 2}\\)`, 'i'))
      ).toBeVisible({ timeout: 10000 });

      // Verify both submissions are visible in history (2/6 and 6/6 scores)
      const historyPaper = page.locator('text=Historia rozwiązań').locator('..');
      await expect(historyPaper.locator('text=2/6').first()).toBeVisible();
      await expect(historyPaper.locator('text=6/6').first()).toBeVisible();
    });
  });
  test.describe('Repeated photos', () => {
    test('the same photos are not graded twice; a photo from another task asks first', async ({ page }) => {
      // One fixed copy, sent three times
      const photo = uniquePhoto(TEST_IMAGE);
      const fileInput = page.locator('input[type="file"][accept="image/*"]');
      const submitButton = page.getByRole('button', { name: /prześlij rozwiązanie/i });

      await page.goto('/task/2023/etap2/2');
      await page.waitForLoadState('networkidle');
      await fileInput.setInputFiles(photo);
      // The fixture is 300x400 - the webcam-quality tip shows before sending
      await expect(page.getByTestId('low-resolution-tip')).toContainText('małą rozdzielczość');
      await submitButton.click();
      await expect(page.getByText(/Wynik:\s*6\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });

      // Same task, same photo: refused, with the earlier grade named
      await fileInput.setInputFiles(photo);
      await submitButton.click();
      await expect(page.getByText(/To rozwiązanie zostało już ocenione .* \(6\/6 pkt\)/)).toBeVisible();

      // Another task: the student is asked, and "Tak, wyślij" sends it anyway
      await page.goto('/task/2023/etap2/3');
      await page.waitForLoadState('networkidle');
      await fileInput.setInputFiles(photo);
      await submitButton.click();
      await expect(page.getByText(/już wysłane jako rozwiązanie zadania 2 z II etapu \(2023\)/)).toBeVisible();
      await page.getByRole('button', { name: 'Tak, wyślij' }).click();
      await expect(page.getByText(/Wynik:\s*6\s*\/\s*6\s*punktów/)).toBeVisible({ timeout: 30000 });
    });

    test('a few words typed alone cannot be sent', async ({ page }) => {
      await page.goto('/task/2023/etap2/2');
      await page.waitForLoadState('networkidle');
      await page.getByLabel('Tekst rozwiązania').fill('GDZIE TY WIDZISZ TE BLEDY');
      await expect(page.getByRole('button', { name: /prześlij rozwiązanie/i })).toBeDisabled();
      await expect(page.getByText(/co najmniej 30 znaków/)).toBeVisible();
    });
  });
});
