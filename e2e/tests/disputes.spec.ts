/**
 * "Nie zgadzam się z oceną": a child disputes a grade, the grader answers, a
 * proposed change waits for the admin's click. The solution text is invented.
 */

import { test, expect, type Page } from '@playwright/test';
import { loginAs, TEST_USERS } from './utils/auth';
import { resetGemini, setGeminiScenario } from './utils/api';

const SHOTS = process.env.E2E_SHOTS;
const shot = async (page: Page, name: string) => {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
};

test.describe('Disputed grades', () => {
  test.beforeEach(async ({ context, request }) => {
    await loginAs(context, TEST_USERS.default);
    await resetGemini(request);
    await setGeminiScenario(request, 'success_score_5');
  });

  test.afterEach(async ({ request }) => {
    await resetGemini(request);
  });

  async function submit(page: Page) {
    await page.goto('/task/2024/etap2/3');
    await page.waitForLoadState('networkidle');
    await page
      .getByLabel('Tekst rozwiązania')
      .fill(`Liczba $n(n+1)$ jest parzysta, bo $n$ albo $n+1$ jest parzyste. Próba ${Date.now()}.`);
    await page.getByRole('button', { name: /prześlij rozwiązanie/i }).click();
    await expect(page.getByText(/Wynik: 5 \/ 6 punktów/)).toBeVisible({ timeout: 30000 });
  }

  test('the grade stays: answer under the result, more messages possible', async ({ page }) => {
    await submit(page);
    const dispute = page.getByTestId('grade-dispute').first();
    await dispute.getByRole('button', { name: 'Nie zgadzam się z oceną' }).click();
    const send = dispute.getByRole('button', { name: 'Wyślij' });
    await expect(send).toBeDisabled();
    await dispute.getByLabel('Z czym się nie zgadzasz?').fill('Gdzie tu jest błąd?');
    await shot(page, 'child-form');
    await send.click();
    await expect(dispute.getByText('Ocena zostaje: 5.')).toBeVisible({ timeout: 20000 });
    await expect(dispute.getByText(/Punkt kosztuje krok/)).toBeVisible();
    await shot(page, 'child-keep');
    await dispute.getByRole('button', { name: 'Nadal się nie zgadzam' }).click();
    await expect(dispute.getByText(/Zostały 2 wiadomości/)).toBeVisible();
  });

  test('a proposed change waits for the admin and then shows everywhere', async ({ page, context }) => {
    await submit(page);
    // The same grade open in the history as well: both follow the dispute
    await page.getByRole('button', { name: /Rozwiń szczegóły rozwiązania numer/ }).first().click();
    await expect(page.getByRole('button', { name: 'Nie zgadzam się z oceną' })).toHaveCount(2);
    const dispute = page.getByTestId('grade-dispute').first();
    await dispute.getByRole('button', { name: 'Nie zgadzam się z oceną' }).click();
    await dispute.getByLabel('Z czym się nie zgadzasz?').fill('Uzasadnienie jest w pierwszej linijce.');
    await dispute.getByRole('button', { name: 'Wyślij' }).click();
    await expect(dispute.getByText(/Proponowana zmiana: 5 → 6/)).toBeVisible({ timeout: 20000 });
    await expect(dispute.getByRole('button')).toHaveCount(0);
    await shot(page, 'child-waiting');
    // The history below follows without a reload
    await expect(page.getByText('Czeka na sprawdzenie').first()).toBeVisible({ timeout: 15000 });

    await page.goto('/my-solutions');
    await expect(page.getByText('Czeka na sprawdzenie').first()).toBeVisible();
    // Stays open while the admin decides
    const openList = await context.newPage();
    await openList.goto('/my-solutions');
    await expect(openList.getByText('Czeka na sprawdzenie')).toHaveCount(1);

    await loginAs(context, TEST_USERS.admin);
    await page.goto('/admin/disputes');
    const card = page.getByTestId('admin-dispute').last();
    await expect(card.getByText('Uzasadnienie jest w pierwszej linijce.')).toBeVisible();
    await shot(page, 'admin');
    const before = await page.getByTestId('admin-dispute').count();
    await card.getByRole('button', { name: 'Zmień na 6' }).click();
    await expect(page.getByTestId('admin-dispute')).toHaveCount(before - 1);

    await loginAs(context, TEST_USERS.default);
    await openList.getByRole('button', { name: /Rozwiń szczegóły rozwiązania zadania 3 z 2024/ }).first().click();
    await expect(openList.getByText('Ocena zmieniona po sprawdzeniu: 6 (było 5).')).toBeVisible();
    // Newest first; earlier runs leave changed grades of their own in the database
    await expect(openList.getByText('Ocena zmieniona', { exact: true }).first()).toBeVisible();
    await expect(openList.getByText('Czeka na sprawdzenie')).toHaveCount(0);
    await openList.close();

    await page.goto('/my-solutions');
    await page.waitForLoadState('networkidle');
    await expect(page.getByText('Ocena zmieniona').first()).toBeVisible();
    await page.getByRole('button', { name: /Rozwiń szczegóły rozwiązania zadania 3 z 2024/ }).first().click();
    await expect(page.getByText('Ocena zmieniona po sprawdzeniu: 6 (było 5).')).toBeVisible();
    await shot(page, 'child-approved');
  });

  test('no button under the maximum score', async ({ page, request }) => {
    await setGeminiScenario(request, 'success_score_6');
    await page.goto('/task/2024/etap2/3');
    await page.waitForLoadState('networkidle');
    await page.getByLabel('Tekst rozwiązania').fill(`Dowód przez parzystość $n(n+1)$, próba ${Date.now()}.`);
    await page.getByRole('button', { name: /prześlij rozwiązanie/i }).click();
    await expect(page.getByText(/Wynik: 6 \/ 6 punktów/)).toBeVisible({ timeout: 30000 });
    await expect(page.getByRole('button', { name: 'Nie zgadzam się z oceną' })).toHaveCount(0);
  });

  test('only an admin sees the disputes', async ({ page }) => {
    await page.goto('/admin/disputes');
    await expect(page.getByText('Brak dostępu')).toBeVisible();
    expect((await page.request.get('/api/admin/disputes')).status()).toBe(403);
  });
});
