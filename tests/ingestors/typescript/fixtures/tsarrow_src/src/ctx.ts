export class Ctx {
	get send(): (s: string) => string {
		return (s) => s;
	}
}
