import { writable } from 'svelte/store';
import { fetchLanguages, fetchDomains } from '$lib/api';

export type Language = {
    code: string;
    name: string;
    native_name: string;
    flag: string;
};

export type Domain = {
    code: string;
    name: string;
    icon: string;
};

export const languages = writable<Language[]>([]);
export const domains = writable<Domain[]>([]);

export const sourceLang = writable<string>('auto');
export const targetLang = writable<string>('en');
export const currentDomain = writable<string>('general');
export const layoutMode = writable<string>('publish');
export const visionLane = writable<string>('auto');
export const selectedModel = writable<string>('');
export type EmbeddedImageMode = 'auto' | 'true' | 'false';
export const translateEmbeddedImages = writable<EmbeddedImageMode>('auto');

export async function loadConfig() {
    try {
        const langData = await fetchLanguages();
        // API returns a flat array of language objects
        const langList = Array.isArray(langData) ? langData : (langData.languages || []);
        languages.set(langList);

        const domData = await fetchDomains();
        const domList = Array.isArray(domData) ? domData : (domData.domains || []);
        domains.set(domList);
        
        // Restore from localStorage if present (user's previous selections)
        const storedSrc = localStorage.getItem('tr_sourceLang');
        const storedTgt = localStorage.getItem('tr_targetLang');
        const storedDom = localStorage.getItem('tr_domain');
        const storedLayout = localStorage.getItem('tr_layoutMode');
        const storedLane = localStorage.getItem('tr_visionLane');
        const storedModel = localStorage.getItem('tr_model');
        const storedEmbedded = localStorage.getItem('tr_translateEmbeddedImages');
        
        if (storedSrc) sourceLang.set(storedSrc);
        if (storedTgt) targetLang.set(storedTgt);
        if (storedDom) currentDomain.set(storedDom);
        if (storedLayout && ['publish', 'strict', 'reflow'].includes(storedLayout)) {
            layoutMode.set(storedLayout);
        }
        if (storedLane && ['auto', 'measure', 'regenerate'].includes(storedLane)) {
            visionLane.set(storedLane);
        }
        if (storedModel !== null) selectedModel.set(storedModel);
        if (storedEmbedded && ['auto', 'true', 'false'].includes(storedEmbedded)) {
            translateEmbeddedImages.set(storedEmbedded as EmbeddedImageMode);
        }
        
        // Persist changes to localStorage
        sourceLang.subscribe(v => localStorage.setItem('tr_sourceLang', v));
        targetLang.subscribe(v => localStorage.setItem('tr_targetLang', v));
        currentDomain.subscribe(v => localStorage.setItem('tr_domain', v));
        layoutMode.subscribe(v => localStorage.setItem('tr_layoutMode', v));
        visionLane.subscribe(v => localStorage.setItem('tr_visionLane', v));
        selectedModel.subscribe(v => localStorage.setItem('tr_model', v));
        translateEmbeddedImages.subscribe(v =>
            localStorage.setItem('tr_translateEmbeddedImages', v)
        );
        
    } catch (e) {
        console.error('Failed to load config:', e);
    }
}
