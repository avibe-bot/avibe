import { type BrowserContext, type Page } from '@playwright/test';
import { copy } from '../support/copy';

export const GUIDE = 'https://developers.openai.com/api/docs/guides/tools-web-search';
export const SOURCES = [
  { index: 1, title: 'Web search — OpenAI API', label: 'developers.openai.com' },
  { index: 2, title: '引用探针来源 — Café', label: 'example.com' },
  // A search that returned no title is attributed by its domain instead.
  { index: 3, title: 'reference.invalid', label: 'reference.invalid' },
];

export type CitationLocale = 'en' | 'zh';

// A titled source is announced with the domain the link actually goes to;
// an untitled one is already named by that domain.
export const badge = (page: Page, source: typeof SOURCES[number], locale: CitationLocale) =>
  page.getByRole('link', {
    name: source.title === source.label
      ? copy('chat.citation.badge', { index: source.index, source: source.title }, locale)
      : copy('chat.citation.badgeWithDomain', { index: source.index, source: source.title, domain: source.label }, locale),
    exact: true,
  }).first();

export async function openCitationFixture(
  page: Page,
  context: BrowserContext,
  locale: CitationLocale,
  onCitedRequest: () => void,
) {
  await page.addInitScript((language) => localStorage.setItem('i18nextLng', language), locale);
  // Every cited destination is served locally. A real request would make this
  // suite depend on the open internet; counting them is also how the
  // "nothing is fetched" property below is asserted rather than assumed.
  await context.route(/developers\.openai\.com|example\.com|reference\.invalid/, (route) => {
    onCitedRequest();
    return route.fulfill({ contentType: 'text/html', body: '<title>Cited source stub</title>' });
  });
  await page.goto('/e2e/citations/fixture.html');
}
