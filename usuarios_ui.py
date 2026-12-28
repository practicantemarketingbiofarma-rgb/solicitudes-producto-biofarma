import streamlit as st
from db import BusinessError, ROLES
from inventario_marketing import display, refresh_message
from reportes import local_time

def password_view(directory,user,required=False):
    st.title("Cambia tu contraseña" if required else "Mi cuenta")
    st.caption(user["email"])
    if required:st.info("Por seguridad, cambia la contraseña temporal antes de acceder a los módulos.")
    if user["email"] in directory.seed:
        st.info("Esta cuenta inicial se administra en Secrets. Pide al administrador autorizado cambiarla allí.")
        return
    with st.form("self_password",clear_on_submit=True):
        old=st.text_input("Contraseña actual / temporal",type="password",max_chars=256)
        new=st.text_input("Nueva contraseña (mínimo 12 caracteres)",type="password",max_chars=256)
        check=st.text_input("Confirma la nueva contraseña",type="password",max_chars=256)
        ok=st.form_submit_button("Cambiar contraseña",type="primary")
    if ok:
        try:directory.change_own(user,old,new,check)
        except BusinessError as e:st.error(str(e))
        except Exception:st.error("No se pudo confirmar el cambio. Contacta al administrador.")
        else:
            for k in list(st.session_state):del st.session_state[k]
            st.session_state["flash"]="Contraseña actualizada. Ingresa de nuevo."
            st.rerun()
    if required and st.button("Cerrar sesión"):
        for k in list(st.session_state):del st.session_state[k]
        st.rerun()

def users_view(directory,user):
    st.title("Usuarios")
    st.caption("Gestiona el acceso individual y los perfiles. Las cuentas existentes en Secrets se conservan protegidas.")
    try:rows=directory.entries(user)
    except BusinessError as e:st.error(str(e));return
    a,b=st.columns(2)
    a.metric("Usuarios activos",sum(bool(r["active"]) for r in rows))
    b.metric("Usuarios inactivos",sum(not r["active"] for r in rows))
    view=st.radio("Administración",["Directorio","Agregar usuario","Editar / restablecer acceso","Bitácora"],horizontal=True,key="users_view")
    if view=="Directorio":
        display([{"Nombre":r["name"],"Correo":r["email"],"Perfil":r["role"],"Estado":"Activo" if r["active"] else "Inactivo",
                  "Origen":r["source"],"Cambio de contraseña pendiente":"Sí" if r["must_change"] else "No"} for r in rows])
    elif view=="Agregar usuario":
        with st.form("add_user",clear_on_submit=True):
            name=st.text_input("Nombre completo *",max_chars=200)
            email=st.text_input("Correo corporativo *",max_chars=254)
            profile=st.selectbox("Perfil",ROLES)
            password=st.text_input("Contraseña temporal (mínimo 12 caracteres)",type="password",max_chars=256)
            confirmation=st.text_input("Confirma la contraseña temporal",type="password",max_chars=256)
            st.caption("Comparte la contraseña temporal por un canal privado. El usuario tendrá que cambiarla en el primer ingreso.")
            ok=st.form_submit_button("Agregar usuario",type="primary")
        if ok:
            try:directory.create(user,email,name,profile,password,confirmation)
            except BusinessError as e:st.error(str(e))
            except Exception:st.error("No se pudo confirmar el alta. Revisa el directorio antes de reintentar.")
            else:refresh_message("Usuario agregado correctamente.")
    elif view=="Editar / restablecer acceso":
        managed={r["email"]:r for r in rows if r["source"]=="Aplicación" and r["email"]!=user["email"]}
        if not managed:st.info("No hay otras cuentas administradas desde la aplicación.");return
        email=st.selectbox("Usuario",list(managed),format_func=lambda k:f"{managed[k]['name']} · {k}",index=None)
        if not email:return
        r=managed[email]
        with st.form("edit_"+email):
            name=st.text_input("Nombre completo",value=r["name"],max_chars=200)
            profile=st.selectbox("Perfil",ROLES,index=ROLES.index(r["role"]))
            active=st.checkbox("Permitir acceso",value=bool(r["active"]))
            ok=st.form_submit_button("Guardar cambios")
        if ok:
            try:directory.edit(user,email,name,profile,active)
            except BusinessError as e:st.error(str(e))
            except Exception:st.error("No se pudo confirmar la modificación. Revisa el directorio.")
            else:refresh_message("Usuario actualizado.")
        with st.form("reset_"+email,clear_on_submit=True):
            new=st.text_input("Nueva contraseña temporal",type="password",max_chars=256)
            confirm=st.text_input("Confirma contraseña temporal",type="password",max_chars=256)
            ok=st.form_submit_button("Restablecer contraseña")
        if ok:
            try:directory.reset(user,email,new,confirm)
            except BusinessError as e:st.error(str(e))
            except Exception:st.error("No se pudo confirmar el restablecimiento.")
            else:refresh_message("Contraseña restablecida. Se solicitará un cambio al ingresar.")
    else:
        display([{"Fecha":local_time(r["created_at"]),"Usuario":r["target_email"],"Responsable":r["actor_name"],"Acción":r["action"],
                  "Detalle":r["detail"]} for r in directory.events(user)])
