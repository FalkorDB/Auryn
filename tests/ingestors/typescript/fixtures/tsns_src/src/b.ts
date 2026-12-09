import { Ev, Child } from './a';
export function use(): number {
	const c = new Child();
	return Ev.signal(c.n) + Ev.Inner.deep() + Ev.twice(1);
}
