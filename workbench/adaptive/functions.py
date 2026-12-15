"""Interpret bounded query and decimal expressions. Never execute supplier Python."""
import ast
from decimal import Decimal
import operator

VERSION = 'query-expressions-3'
OPS = {ast.Add:operator.add, ast.Sub:operator.sub, ast.Mult:operator.mul, ast.Div:operator.truediv}


def signature(code):
    if not isinstance(code, str) or len(code) > 2400:
        raise ValueError('LIMIT')
    tree = ast.parse(code)
    if len(list(ast.walk(tree))) > 160 or len(tree.body) != 1:
        raise ValueError('LIMIT')
    fn = tree.body[0]
    if not isinstance(fn, ast.FunctionDef) or fn.decorator_list or len(fn.body) != 1 or not isinstance(fn.body[0], ast.Return):
        raise ValueError('BAD_FUNCTION')
    args = fn.args
    if args.vararg or args.kwarg or args.defaults or args.kwonlyargs or args.posonlyargs:
        raise ValueError('BAD_FUNCTION')
    return [a.arg for a in args.args], fn.body[0].value


def queries(code, arguments):
    names, expr = signature(code)
    if not names or names[0] != 'query' or set(names[1:]) != set(arguments):
        raise ValueError('BAD_FUNCTION')
    result = []
    def value(node, env):
        if isinstance(node, ast.Name) and node.id in env:
            return env[node.id]
        if isinstance(node, ast.Constant) and type(node.value) in (int, str):
            return node.value
        if isinstance(node, (ast.List, ast.Tuple)):
            return [value(n, env) for n in node.elts]
        raise ValueError('BAD_FUNCTION')

    def expand(node, env):
        if len(result) >= 24:
            raise ValueError('LIMIT')
        if isinstance(node, ast.ListComp):
            if len(node.generators) > 2:
                raise ValueError('LIMIT')
            envs = [env]
            for g in node.generators:
                if g.ifs or g.is_async or not isinstance(g.target, ast.Name):
                    raise ValueError('BAD_FUNCTION')
                new = []
                for scope in envs:
                    values = value(g.iter, scope)
                    if not isinstance(values, list) or not 0 < len(values) <= 24 or len(new)+len(values) > 24:
                        raise ValueError('LIMIT')
                    new.extend({**scope, g.target.id: x} for x in values)
                envs = new
            for scope in envs:
                expand(node.elt, scope)
        elif isinstance(node, (ast.List, ast.Tuple)):
            for item in node.elts:
                expand(item, env)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'query'
              and len(node.args) == 1 and all(k.arg for k in node.keywords)):
            result.append(dict(api=value(node.args[0], env), **{k.arg:value(k.value, env) for k in node.keywords}))
        else:
            raise ValueError('BAD_FUNCTION')
    expand(expr, arguments)
    if not result:
        raise ValueError('BAD_FUNCTION')
    return result


def calculate(code, inputs, facts):
    names, expr = signature(code)
    if sorted(names) != sorted(inputs) or not inputs:
        raise ValueError('BAD_FUNCTION')
    used = set()
    def check_segments(node):
        """A component may be divided by its total, but never added to it."""
        refs=[inputs[v.id] for v in ast.walk(node) if isinstance(v,ast.Name) and v.id in inputs]
        parts=[facts[r] for r in refs if facts[r].get('category')]
        if len(parts)<2:
            return
        if len({p['category'] for p in parts})>1:
            raise ValueError('UNITS')
        if isinstance(node.op,ast.Add):
            keys=[(p['company'],p['period'],p['field'],p.get('item')) for p in parts]
            if len(set(keys))!=len(keys) or len({p.get('group')=='合计' for p in parts})>1:
                raise ValueError('UNITS')
        if isinstance(node.op,ast.Div) and len({p.get('group')=='合计' for p in parts})>1:
            def scope(total):
                return {(p['company'],p['period'],p['field']) for p in parts if (p.get('group')=='合计')==total}
            if scope(True)!=scope(False):
                raise ValueError('UNITS')
    def rate_unit(node,au,bu):
        # Only directly matched observations can establish a compound unit.
        if (not au or not isinstance(node.left,ast.Name) or not isinstance(node.right,ast.Name)
                or any(c in au+bu for c in ('%','/','％'))):
            raise ValueError('UNITS')
        left,right=(facts[inputs[v.id]] for v in (node.left,node.right))
        if (left.get('api')!='material_cell' or right.get('api')!='material_cell'
                or left.get('item')!=right.get('item') or left['period']!=right['period']
                or left['period']=='未标日期' or not left.get('item') and left['materialId']!=right['materialId']):
            raise ValueError('UNITS')
        return au+'/'+bu

    def evaluate(node):
        if isinstance(node, ast.Name) and node.id in inputs:
            used.add(node.id)
            proof = facts[inputs[node.id]]
            return Decimal(proof['value']), proof['unit']
        if isinstance(node, ast.Constant) and node.value in (0,1,100):
            return Decimal(node.value), ''
        if isinstance(node, ast.BinOp) and type(node.op) in OPS:
            a, au = evaluate(node.left)
            b, bu = evaluate(node.right)
            if au and bu:
                check_segments(node)
            if isinstance(node.op, (ast.Add, ast.Sub)):
                if au != bu:
                    raise ValueError('UNITS')
                unit = au
            elif isinstance(node.op, ast.Div):
                if b <= 0:
                    raise ValueError('BASE')
                unit = au if not bu else '' if au==bu else rate_unit(node,au,bu)
            else:
                if au and bu:
                    raise ValueError('UNITS')
                unit = au or bu
            return OPS[type(node.op)](a, b), unit
        raise ValueError('BAD_FUNCTION')
    value, unit = evaluate(expr)
    if (unit=='%' and isinstance(expr,ast.BinOp) and isinstance(expr.op,ast.Sub)
            and isinstance(expr.left,ast.Name) and isinstance(expr.right,ast.Name)):
        unit='个百分点'
    if used != set(names) or not value.is_finite():
        raise ValueError('BAD_FUNCTION')
    return dict(value=str(value), unit=unit, inputs=inputs, formula=ast.unparse(expr), code=code, version=VERSION)
