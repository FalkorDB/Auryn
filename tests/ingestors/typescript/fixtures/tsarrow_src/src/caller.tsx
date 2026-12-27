import { useThing } from './hooks/useThing';
import { useThing as useIt } from './hooks/useThing';
import { useThing as useAliased } from '@/hooks/useThing';
import * as hooks from './hooks';
import { useOther, Card as BarrelCard, Wrapped, answer } from './hooks';
import { fnExpr, Typed, generic, load, splitDecl } from './hooks/shapes';
import Card from './Card';

export function direct() {
	return useThing();
}

export function shapes() {
	fnExpr(1);
	Typed({ label: 'x' });
	generic(2);
	return splitDecl();
}

export async function awaited() {
	return await load();
}

export function imports() {
	useIt();
	useAliased();
	useOther();
	return hooks.fnExpr(2);
}

export const Page = () => {
	return <section><Card /><BarrelCard></BarrelCard><Wrapped /></section>;
};

export function values(register: (f: unknown) => void) {
	register(useThing);
	const handlers = [fnExpr].map((f) => f);
	return <form action={load} onClick={generic}>{answer}{handlers.length}</form>;
}

export function shadowed() {
	const useThing = () => 0;
	declared();
	return useThing();
}

export const walk = (n: number): number => (n > 0 ? walk(n - 1) : 0);

import { Ctx } from './ctx';
export const greet = (c: Ctx) => c.send('hi');
