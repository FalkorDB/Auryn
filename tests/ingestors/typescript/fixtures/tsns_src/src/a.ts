export namespace Ev {
	export function signal(x: number): number {
		return helper(x);
	}
	function helper(x: number): number {
		return x + 1;
	}
	export const twice = (x: number): number => signal(signal(x));
	export namespace Inner {
		export function deep(): number { return signal(1); }
	}
}
export class Other {
	constructor() { }
}
export class Base {
	constructor(public n: number) { }
	m(): number { return this.n; }
}
export class Child extends Base {
	private o: Other;
	constructor() {
		super(2);
		this.o = new Other();
	}
	m(): number { return super.m() + 1; }
}
