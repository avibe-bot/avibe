// Where the moving drawings lie. A module of its own, loaded with the first one that plays.
export const moving = import.meta.glob<string>('../assets/noto/*.json', { eager: true, query: '?url&no-inline', import: 'default' });
