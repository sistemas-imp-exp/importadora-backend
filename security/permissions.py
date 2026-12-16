from rest_framework.permissions import SAFE_METHODS, BasePermission

AREA_TESORERIA = "TES"
AREA_INVENTARIO = "INV"
AREA_CARTERA = "CAR"
AREA_GANADO = "GAN"
AREA_ADMIN = "ADMIN"
# No es un módulo: autoriza a corregir entradas que ya tienen salidas (junto con INV).
AREA_SUPERVISOR_INVENTARIO = "INVSUP"


def tiene_area(user, codigo, escritura=False):
    """
    Misma regla que `hasArea`/`puedeEditar` del frontend (AuthProvider): el
    superusuario pasa siempre; los demás necesitan el área asignada y activa,
    y para escribir (crear, editar, eliminar) además que no sea de solo lectura.
    """
    if not (user and user.is_authenticated):
        return False
    if user.is_superuser:
        return True
    asignaciones = user.areas.filter(area__codigo=codigo, area__activo=True)
    if escritura:
        asignaciones = asignaciones.filter(solo_lectura=False)
    return asignaciones.exists()


class TieneArea(BasePermission):
    """Base para las permission classes por área; las subclases fijan `area`."""

    area = None
    message = "No tienes acceso a esta área."

    def has_permission(self, request, view):
        # Consultar y descargar son GET/HEAD/OPTIONS; todo lo demás modifica.
        escritura = request.method not in SAFE_METHODS
        if tiene_area(request.user, self.area, escritura=escritura):
            return True
        if escritura and tiene_area(request.user, self.area):
            self.message = "Tu acceso a esta área es de solo lectura."
        return False


class AreaTesoreria(TieneArea):
    area = AREA_TESORERIA


class AreaInventario(TieneArea):
    area = AREA_INVENTARIO


class AreaCartera(TieneArea):
    area = AREA_CARTERA


class AreaGanado(TieneArea):
    area = AREA_GANADO


class AreaInventarioOCartera(BasePermission):
    """Lo que comparten las dos áreas (Resguardos): basta una de ellas, con escritura para modificar."""

    message = "No tienes acceso a esta área."

    def has_permission(self, request, view):
        escritura = request.method not in SAFE_METHODS
        areas = (AREA_INVENTARIO, AREA_CARTERA)
        if any(tiene_area(request.user, area, escritura=escritura) for area in areas):
            return True
        if escritura and any(tiene_area(request.user, area) for area in areas):
            self.message = "Tu acceso a esta área es de solo lectura."
        return False
