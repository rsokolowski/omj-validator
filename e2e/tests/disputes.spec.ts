/**
 * "Nie zgadzam się z oceną": a child disputes a grade; the grader raises it at
 * once or keeps it, and a grade kept twice waits for the admin. The solution
 * text is invented.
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
    const history = page.getByRole('heading', { name: /Historia rozwiązań/ });
    const before = (await history.count()) ? Number((await history.innerText()).match(/\((\d+)\)/)?.[1]) : 0;
    await page
      .getByLabel('Tekst rozwiązania')
      .fill(`Liczba $n(n+1)$ jest parzysta, bo $n$ albo $n+1$ jest parzyste. Próba ${Date.now()}.`);
    await page.getByRole('button', { name: /prześlij rozwiązanie/i }).click();
    await expect(page.getByText(/Wynik: 5 \/ 6 punktów/)).toBeVisible({ timeout: 30000 });
    // The history reloads after the result; until then its first row is an older solution
    await expect(history).toHaveText(`Historia rozwiązań (${before + 1})`);
  }

  async function say(page: Page, button: string, message: string) {
    const dispute = page.getByTestId('grade-dispute').first();
    await dispute.getByRole('button', { name: button }).click();
    await dispute.getByLabel('Z czym się nie zgadzasz?').fill(message);
    await dispute.getByRole('button', { name: 'Wyślij' }).click();
    return dispute;
  }

  test('the grade stays: answer under the result, one more message possible', async ({ page }) => {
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
    await expect(dispute.getByText(/Jeśli program nie zmieni oceny, pracę obejrzy człowiek/)).toBeVisible();
    await shot(page, 'child-second-message');
  });

  test('a raised grade changes at once and everywhere', async ({ page, context }) => {
    await submit(page);
    // The same grade open in the history as well: both follow the dispute
    await page.getByRole('button', { name: /Rozwiń szczegóły rozwiązania numer/ }).first().click();
    await expect(page.getByRole('button', { name: 'Nie zgadzam się z oceną' })).toHaveCount(2);
    const dispute = await say(page, 'Nie zgadzam się z oceną', 'Uzasadnienie jest w pierwszej linijce.');
    await expect(dispute.getByText('Ocena zmieniona po sprawdzeniu: 6 (było 5).')).toBeVisible({ timeout: 20000 });
    await expect(page.getByText(/Wynik: 6 \/ 6 punktów/)).toBeVisible();
    await expect(dispute.getByRole('button')).toHaveCount(0);
    // The history below follows without a reload
    await expect(page.getByText('Ocena zmieniona', { exact: true }).first()).toBeVisible({ timeout: 15000 });
    await shot(page, 'child-raised');

    await page.goto('/my-solutions');
    await expect(page.getByText('Ocena zmieniona', { exact: true }).first()).toBeVisible();

    // Nothing for the admin to decide
    await loginAs(context, TEST_USERS.admin);
    await page.goto('/admin/disputes');
    await expect(page.getByText('Odwołania od ocen')).toBeVisible();
    await page.waitForLoadState('networkidle');
    await expect(page.getByText('Uzasadnienie jest w pierwszej linijce.')).toHaveCount(0);
  });

  test('a grade kept twice waits for the admin, who picks the score and adds a note', async ({ page, context }) => {
    await submit(page);
    let dispute = await say(page, 'Nie zgadzam się z oceną', 'Gdzie tu jest błąd?');
    await expect(dispute.getByText('Ocena zostaje: 5.')).toBeVisible({ timeout: 20000 });
    const second = `Dalej uważam, że jest dobrze. Próba ${Date.now()}.`;
    dispute = await say(page, 'Nadal się nie zgadzam', second);
    await expect(dispute.getByText(/Ocena na razie zostaje: 5\. Teraz pracę obejrzy człowiek/)).toBeVisible({
      timeout: 20000,
    });
    await expect(dispute.getByRole('button')).toHaveCount(0);
    await expect(page.getByText('Pracę sprawdzi człowiek').first()).toBeVisible({ timeout: 15000 });
    await shot(page, 'child-waiting');

    // Stays open while the admin decides
    const openList = await context.newPage();
    await openList.goto('/my-solutions');
    await expect(openList.getByText('Pracę sprawdzi człowiek').first()).toBeVisible();

    await loginAs(context, TEST_USERS.admin);
    await page.goto('/admin/disputes');
    const card = page.getByTestId('admin-dispute').filter({ hasText: second });
    await expect(card.getByRole('button', { name: 'Zostaw 5' })).toBeVisible();
    const note = card.getByLabel('Wiadomość dla ucznia (opcjonalnie)');
    await note.fill('x'.repeat(1001));
    await expect(card.getByRole('button', { name: 'Zmień na 6' })).toBeDisabled();
    await note.fill('Krok \\(n(n+1)\\) jest w pracy.');
    await expect(card.getByText('Podgląd wiadomości')).toBeVisible();
    const words = 'Masz rację, krok jest w pracy.\nNastępnym razem napisz, że $n(n+1)$ jest parzyste.';
    await note.fill(words);
    await expect(card.getByText('Podgląd wiadomości')).toBeVisible();
    // A look at the earlier decisions does not lose the note
    await page.getByRole('button', { name: 'Ostatnie 50 wiadomości' }).click();
    await expect(card.getByText('Uczeń').first()).toBeVisible();
    await page.getByRole('button', { name: 'Czekają na decyzję' }).click();
    await expect(note).toHaveValue(words);
    await shot(page, 'admin');
    await card.getByRole('button', { name: 'Zmień na 6' }).click();
    await expect(card).toHaveCount(0);

    await loginAs(context, TEST_USERS.default);
    await openList.getByRole('button', { name: /Rozwiń szczegóły rozwiązania zadania 3 z 2024/ }).first().click();
    await expect(openList.getByText('Pracę sprawdził człowiek. Ocena zmieniona: 6 (było 5).')).toBeVisible();
    await expect(openList.getByText('Osoba sprawdzająca')).toBeVisible();
    await expect(openList.getByText(/Masz rację, krok jest w pracy\./)).toBeVisible();
    await shot(openList, 'child-approved');
    await openList.close();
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
