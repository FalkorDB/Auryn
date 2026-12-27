type Props = { label: string };
type FC<P> = (props: P) => unknown;
const memo = <T,>(f: T): T => f;

export const fnExpr = function (n: number): number {
	return n + 1;
};
export const Typed: FC<Props> = ({ label }) => label;
export const generic = <T,>(x: T): T => x;
export const load = async (): Promise<number> => 1;
export const splitDecl =
	async (): Promise<Record<string, boolean>> => {
		return { a: true };
	};
export const answer = 42;
export const Wrapped = memo(() => null);
export type Shape = { kind: string };
